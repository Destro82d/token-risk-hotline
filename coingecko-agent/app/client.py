"""CoinGecko Pro API client with a fixture (offline) mode.

Live mode reads the API key from the COINGECKO_API_KEY environment variable and
sends it in the x-cg-pro-api-key header, per CoinGecko's Analyst/Pro auth.
Fixture mode serves previously captured real API responses from fixtures/, so
the memo pipeline runs end-to-end with no key and no network.

Stdlib only (urllib). No third-party dependencies.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_URL = "https://pro-api.coingecko.com/api/v3"
DEMO_BASE_URL = "https://api.coingecko.com/api/v3"
# tier -> (base url, auth header, env var holding the key)
TIERS = {
    "pro": (BASE_URL, "x-cg-pro-api-key", "COINGECKO_API_KEY"),
    "demo": (DEMO_BASE_URL, "x-cg-demo-api-key", "COINGECKO_DEMO_API_KEY"),
}
NETWORK = "solana"
APP_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = APP_DIR / "fixtures"


class CoinGeckoError(Exception):
    def __init__(self, status, body):
        # Status 0 marks a local, user-facing problem (no key, missing
        # fixture) — its message stands alone without an API-error prefix.
        super().__init__(body[:300] if status == 0
                         else f"CoinGecko API error {status}: {body[:300]}")
        self.status = status
        self.body = body


class GateInputError(ValueError):
    """Bad user input (e.g. a malformed address). Message is user-facing."""


_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _base58_decode(text):
    n = 0
    for ch in text:
        idx = _BASE58_ALPHABET.find(ch)
        if idx < 0:
            return None
        n = n * 58 + idx
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(text) - len(text.lstrip("1"))
    return b"\x00" * pad + raw


def validate_solana_address(address, label="token address"):
    """Return the stripped address, or raise GateInputError with a clean,
    one-sentence explanation. A Solana address is base58 decoding to
    exactly 32 bytes (32-44 characters)."""
    if address is not None and not isinstance(address, str):
        raise GateInputError(
            f"invalid Solana {label} — expected a base58 address string "
            "(32-44 characters).")
    addr = (address or "").strip()
    if not addr:
        raise GateInputError(
            f"{label} is required — paste a Solana address "
            "(base58, 32-44 characters).")
    if addr[:2].lower() == "0x":
        raise GateInputError(
            f"that {label} looks like an Ethereum (0x…) address — this gate "
            "checks Solana tokens; paste a Solana mint address "
            "(base58, 32-44 characters).")
    decoded = _base58_decode(addr) if 32 <= len(addr) <= 44 else None
    if decoded is None or len(decoded) != 32:
        shown = addr if len(addr) <= 48 else addr[:48] + "…"
        raise GateInputError(
            f"invalid Solana {label} '{shown}' — expected a base58 address "
            "(32-44 characters); check for typos, spaces, or a truncated paste.")
    return addr


class LiveClient:
    """Calls the real CoinGecko API on one tier ("pro" or "demo").

    Pro (Analyst) and Demo keys use different hosts and auth headers;
    sending one tier's key to the other tier's host is rejected, so
    tier, host, header and env var are bound together here."""

    def __init__(self, api_key=None, timeout=None, tier="pro"):
        if tier not in TIERS:
            raise CoinGeckoError(0, f"unknown CoinGecko tier {tier!r}")
        self.tier = tier
        self.base_url, self._header, self._env_var = TIERS[tier]
        # Voice budget: a hung endpoint must fail into "not reported"
        # facts within seconds, never leave a caller in silence.
        try:
            self.timeout = float(timeout or os.environ.get(
                "COINGECKO_TIMEOUT_SECONDS") or 8)
        except ValueError:
            self.timeout = 8.0
        self.api_key = api_key or os.environ.get(self._env_var, "")
        if not self.api_key:
            raise CoinGeckoError(
                0, f"live {tier} mode needs a CoinGecko API key — set "
                   f"{self._env_var} in the environment, or run with "
                   "--fixtures for offline demo data.")

    def get(self, path, params=None):
        url = f"{self.base_url}/{path.lstrip('/')}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url)
        req.add_header(self._header, self.api_key)
        req.add_header("Accept", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if e.code in (401, 403):
                body += (f" — the {self.tier} API key was rejected or has "
                         "expired. Check the key's plan/expiry, or run "
                         "with --fixtures for labelled demo data.")
            elif e.code == 429:
                body += " — rate limit hit; wait a minute and try again."
            raise CoinGeckoError(e.code, body)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            raise CoinGeckoError(
                0, f"could not reach the CoinGecko API ({type(e).__name__}) — "
                   "check the network connection and try again.")


class FixtureClient:
    """Serves captured real API responses from fixtures/<slug>/.

    Endpoint lookup goes through the token's manifest.json, which records the
    exact endpoint and parameters each file was captured from.
    """

    def __init__(self, slug):
        self.dir = FIXTURES_DIR / slug
        manifest_path = self.dir / "manifest.json"
        if not manifest_path.exists():
            raise CoinGeckoError(0, f"no fixtures for slug {slug!r} at {self.dir}")
        self.manifest = json.loads(manifest_path.read_text())
        self._by_endpoint = {}
        for entry in self.manifest["files"]:
            if entry.get("endpoint") and entry.get("status") == 200:
                self._by_endpoint[entry["endpoint"]] = entry["file"]
        self.captured_at = max(
            (e["captured_at_utc"] for e in self.manifest["files"] if e.get("captured_at_utc")),
            default=None,
        )
        self._shared = None

    def _shared_client(self):
        if self._shared is None:
            shared = FixtureClient.__new__(FixtureClient)
            shared.dir = FIXTURES_DIR / "_shared"
            shared.manifest = json.loads((shared.dir / "manifest.json").read_text())
            shared._by_endpoint = {
                e["endpoint"]: e["file"]
                for e in shared.manifest["files"]
                if e.get("endpoint") and e.get("status") == 200
            }
            shared.captured_at = self.captured_at
            shared._shared = shared
            self._shared = shared
        return self._shared

    def get(self, path, params=None):
        path = path.lstrip("/")
        if path in self._by_endpoint:
            return json.loads((self.dir / self._by_endpoint[path]).read_text())
        shared = self._shared_client()
        if path in shared._by_endpoint:
            return json.loads((shared.dir / shared._by_endpoint[path]).read_text())
        raise CoinGeckoError(0, f"no fixture captured for endpoint {path!r}")


def fixture_slug_for(address):
    """Return the fixture slug whose manifest matches this token address."""
    if not FIXTURES_DIR.exists():
        return None
    for child in sorted(FIXTURES_DIR.iterdir()):
        manifest = child / "manifest.json"
        if child.name.startswith("_") or not manifest.exists():
            continue
        data = json.loads(manifest.read_text())
        if data.get("token_address") == address:
            return child.name
    return None
