"""Direct Solana RPC verification layer.

Reads the chain itself instead of trusting an index: mint/freeze authorities,
Token-2022 extensions (permanent delegate, transfer hook, transfer fee,
default account state, pausable), and largest-holder cross-checks.

Public endpoint only (https://api.mainnet-beta.solana.com), stdlib urllib,
no API key. Fixture mode serves captured RPC responses from
fixtures/<slug>/chain_*.json so the whole pipeline runs offline.

Honesty rules: a failed or throttled RPC call renders "chain check
unavailable" and the rubric scores conservatively from CoinGecko data alone.
Nothing here invents a chain figure.

Holder derivation, in order:
1. getTokenLargestAccounts (top 20 accounts).
2. Fallback: getProgramAccounts with a mint memcmp filter and an
   amount-only data slice, capped at MAX_SCAN_BYTES. The public endpoint
   throttles both methods for popular tokens; when both fail the holder
   cross-check is reported unavailable and CoinGecko holder data stands
   alone, named as a gap.
"""
import base64
import json
import struct
import time
import urllib.error
import urllib.request
from pathlib import Path

RPC_URL = "https://api.mainnet-beta.solana.com"
SPL_TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
MAX_SCAN_BYTES = 8 * 1024 * 1024
APP_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = APP_DIR / "fixtures"


class ChainError(Exception):
    pass


class LiveChainClient:
    """JSON-RPC client with bounded retries and honest failure."""

    def __init__(self, url=RPC_URL, retries=3, backoff=2.0, timeout=30):
        self.url = url
        self.retries = retries
        self.backoff = backoff
        self.timeout = timeout

    def call(self, method, params, max_bytes=None):
        last = None
        for attempt in range(self.retries):
            try:
                body = json.dumps({"jsonrpc": "2.0", "id": 1,
                                   "method": method, "params": params}).encode()
                req = urllib.request.Request(self.url, data=body, headers={
                    "Content-Type": "application/json",
                    "User-Agent": "pre-entry-gate/1.0",
                })
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read(max_bytes + 1) if max_bytes else resp.read()
                if max_bytes and len(raw) > max_bytes:
                    raise ChainError(
                        f"{method}: response exceeds {max_bytes} byte scan cap; "
                        "holder scan too large for the public endpoint")
                payload = json.loads(raw.decode("utf-8"))
                if payload.get("error"):
                    raise ChainError(f"{method}: RPC error {payload['error']}")
                return payload
            except ChainError:
                raise
            except Exception as e:  # HTTP 429, disconnects, timeouts
                last = e
                if attempt < self.retries - 1:
                    time.sleep(self.backoff * (attempt + 1))
        raise ChainError(f"{method}: unavailable after {self.retries} attempts "
                         f"({type(last).__name__}: {str(last)[:120]})")

    def get_account_info(self, address):
        return self.call("getAccountInfo", [address, {"encoding": "jsonParsed"}])

    def get_largest_accounts(self, address):
        return self.call("getTokenLargestAccounts", [address])

    def get_program_accounts(self, program_id, mint):
        return self.call("getProgramAccounts", [program_id, {
            "encoding": "base64",
            "dataSlice": {"offset": 64, "length": 8},
            "filters": [{"memcmp": {"offset": 0, "bytes": mint}}],
        }], max_bytes=MAX_SCAN_BYTES)


class FixtureChainClient:
    """Serves captured RPC responses from fixtures/<slug>/chain_*.json.

    Manifest entries for chain captures carry an "rpc_method" key (the
    CoinGecko FixtureClient keys on "endpoint" and ignores them).
    """

    def __init__(self, slug):
        self.dir = FIXTURES_DIR / slug
        manifest_path = self.dir / "manifest.json"
        if not manifest_path.exists():
            raise ChainError(f"no fixtures for slug {slug!r}")
        self.manifest = json.loads(manifest_path.read_text())
        self._by_method = {}
        for entry in self.manifest["files"]:
            if entry.get("rpc_method"):
                self._by_method[entry["rpc_method"]] = entry
        if not self._by_method:
            raise ChainError(f"no chain fixtures captured for slug {slug!r}")

    def _load(self, method):
        entry = self._by_method.get(method)
        if entry is None:
            raise ChainError(f"{method}: no chain fixture captured")
        if entry.get("status") != 200:
            raise ChainError(f"{method}: capture recorded status "
                             f"{entry.get('status')} ({entry.get('error', 'unavailable')})")
        return json.loads((self.dir / entry["file"]).read_text())

    def get_account_info(self, address):
        return self._load("getAccountInfo")

    def get_largest_accounts(self, address):
        return self._load("getTokenLargestAccounts")

    def get_program_accounts(self, program_id, mint):
        return self._load("getProgramAccounts")


def parse_mint(account_info_payload):
    """Extract mint facts from a getAccountInfo jsonParsed payload."""
    value = ((account_info_payload or {}).get("result") or {}).get("value")
    if not value:
        raise ChainError("getAccountInfo: account not found on-chain")
    owner = value.get("owner")
    parsed = ((value.get("data") or {}).get("parsed") or {})
    info = parsed.get("info") or {}
    if parsed.get("type") != "mint" or not info:
        raise ChainError("getAccountInfo: account is not a parsed mint")
    extensions = {}
    for ext in info.get("extensions") or []:
        extensions[ext.get("extension")] = ext.get("state") or {}
    decimals = info.get("decimals")
    supply_raw = info.get("supply")
    supply_ui = None
    if supply_raw is not None and decimals is not None:
        try:
            supply_ui = int(supply_raw) / (10 ** int(decimals))
        except (TypeError, ValueError):
            supply_ui = None
    return {
        "program_id": owner,
        "is_token_2022": owner == TOKEN_2022_PROGRAM,
        "mint_authority": info.get("mintAuthority"),
        "freeze_authority": info.get("freezeAuthority"),
        "decimals": decimals,
        "supply_raw": supply_raw,
        "supply_ui": supply_ui,
        "extensions": extensions,
    }


def _shares(amounts, supply_raw):
    """amounts: list of raw integer amounts. Returns share stats vs supply."""
    total = None
    try:
        total = int(supply_raw) if supply_raw is not None else None
    except (TypeError, ValueError):
        total = None
    if not total:
        return {"top1_pct": None, "top10_pct": None}
    ordered = sorted(amounts, reverse=True)
    return {
        "top1_pct": ordered[0] / total * 100.0 if ordered else None,
        "top10_pct": sum(ordered[:10]) / total * 100.0 if ordered else None,
    }


def parse_largest_accounts(payload, supply_raw):
    values = ((payload or {}).get("result") or {}).get("value") or []
    amounts = []
    top = []
    for v in values:
        try:
            amt = int(v.get("amount"))
        except (TypeError, ValueError):
            continue
        amounts.append(amt)
        top.append({"address": v.get("address"), "amount_raw": amt,
                    "ui_amount": v.get("uiAmount")})
    shares = _shares(amounts, supply_raw)
    return {"method": "getTokenLargestAccounts", "accounts_returned": len(values),
            "nonzero_accounts": sum(1 for a in amounts if a > 0),
            "top_accounts": top[:5], **shares}


def parse_program_accounts(payload, supply_raw):
    values = (payload or {}).get("result") or []
    amounts = []
    top = []
    for v in values:
        data = ((v.get("account") or {}).get("data") or [None])[0]
        if not data:
            continue
        raw = base64.b64decode(data)
        if len(raw) < 8:
            continue
        amt = struct.unpack("<Q", raw[:8])[0]
        amounts.append(amt)
        top.append({"address": v.get("pubkey"), "amount_raw": amt})
    top.sort(key=lambda t: -t["amount_raw"])
    shares = _shares(amounts, supply_raw)
    return {"method": "getProgramAccounts", "accounts_returned": len(values),
            "nonzero_accounts": sum(1 for a in amounts if a > 0),
            "top_accounts": top[:5], **shares}


def fetch_chain(client, address):
    """Run the chain checks. Returns a dict; failures are recorded, not raised.

    Keys: status ("ok" | "partial" | "unavailable"), mint (parse_mint dict or
    None), holders (parse dict or None), holders_method, errors [str].
    """
    out = {"status": "unavailable", "mint": None, "holders": None,
           "holders_method": None, "errors": []}
    try:
        out["mint"] = parse_mint(client.get_account_info(address))
    except Exception as e:
        out["errors"].append(f"getAccountInfo: {e}")
        return out
    supply_raw = out["mint"]["supply_raw"]
    try:
        out["holders"] = parse_largest_accounts(
            client.get_largest_accounts(address), supply_raw)
        out["holders_method"] = "getTokenLargestAccounts"
    except Exception as e:
        out["errors"].append(f"getTokenLargestAccounts: {e}")
        try:
            out["holders"] = parse_program_accounts(
                client.get_program_accounts(out["mint"]["program_id"], address),
                supply_raw)
            out["holders_method"] = "getProgramAccounts"
        except Exception as e2:
            out["errors"].append(f"getProgramAccounts fallback: {e2}")
    out["status"] = "ok" if out["holders"] else "partial"
    return out
