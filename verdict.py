#!/usr/bin/env python3
"""Deterministic token-risk verdict for the voice hotline.

Wraps the CoinGecko agent vendored into this repo at
``coingecko-agent/`` (override with ``COINGECKO_AGENT_DIR`` to point at
another checkout). The rubric logic is *imported* from that package,
never re-implemented here:
``app.memo.run`` -> ``app.fetch.fetch_token`` + ``app.rubric.score``.

Modes
-----
- fixture (default, no key, no network): captured demo data for the
  alias-map tokens below.
- live: only when ``COINGECKO_API_KEY`` is set in the environment (or
  ``mode="live"`` is passed explicitly). Live mode calls the CoinGecko
  Pro API and the public Solana RPC via the existing agent.

Unknown or ambiguous input returns a spoken clarification prompt.
This module never guesses which token a caller meant.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

# Solana base58 alphabet excludes 0, O, I and l. Length 32-44 chars;
# full 32-byte decode validation is delegated to the agent's
# validate_solana_address when available.
ADDRESS_RE = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")

# Demo alias map: spoken/typed name -> mint address (fixture tokens).
# Addresses copied from app/fixtures/*/manifest.json in the agent repo.
ALIASES = {
    "sol": "So11111111111111111111111111111111111111112",
    "wrapped sol": "So11111111111111111111111111111111111111112",
    "wsol": "So11111111111111111111111111111111111111112",
    "solana": "So11111111111111111111111111111111111111112",
    "funny": "GVzhPxhxLNBvV7jQJBBa5RvzGexxm6PxcE2NGohLpump",
    "funny money": "GVzhPxhxLNBvV7jQJBBa5RvzGexxm6PxcE2NGohLpump",
    "weirdcat": "BoJ2Lp8deYSAy7FWCePwiaSduMjYeJsyN6t4aqZWpump",
    "weird cat": "BoJ2Lp8deYSAy7FWCePwiaSduMjYeJsyN6t4aqZWpump",
    "ant": "ANTBTZQ1EUuTxUs3tfeampxdqTWPHmwyJmcWj4xoAyNe",
}

CLARIFICATION = (
    "I could not identify that token, and I will not guess. "
    "Please say a demo token name like Solana, Funny Money, Weird Cat, "
    "or Ant, or paste the full Solana token address in the chat box."
)

_agent = None


def _agent_root():
    env = os.environ.get("COINGECKO_AGENT_DIR")
    if env:
        return Path(env).expanduser()
    # Vendored copy shipped with the hotline, so the repo deploys
    # standalone (e.g. Railway) with no sibling checkout.
    return Path(__file__).resolve().parent / "coingecko-agent"


def _load_agent():
    """Import app.memo from the existing agent by path (cached)."""
    global _agent
    if _agent is not None:
        return _agent
    root = _agent_root()
    if not (root / "app" / "memo.py").exists():
        raise RuntimeError(
            f"CoinGecko agent not found at {root} "
            "(set COINGECKO_AGENT_DIR to its folder)")
    root_str = str(root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    existing = sys.modules.get("app")
    if existing is not None:
        pkg_file = getattr(existing, "__file__", "") or ""
        if root_str not in pkg_file:
            raise RuntimeError(
                f"a different 'app' package is already imported from "
                f"{pkg_file!r}; cannot also load the CoinGecko agent")
    from app import memo  # noqa: E402  (path set up above)
    from app.client import CoinGeckoError, GateInputError, validate_solana_address
    _agent = {
        "memo": memo,
        "CoinGeckoError": CoinGeckoError,
        "GateInputError": GateInputError,
        "validate": validate_solana_address,
    }
    return _agent


def _normalise(text):
    return re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower()).strip()


def resolve_token(query):
    """Resolve free text to a mint address.

    Returns (address, matched_by) or (None, reason) where reason is
    "unknown" or "ambiguous". Never guesses.
    """
    if not query or not isinstance(query, str):
        return None, "unknown"
    # 1. A pasted address anywhere in the text wins, if it validates.
    candidates = ADDRESS_RE.findall(query)
    valid = []
    for cand in candidates:
        try:
            valid.append(_load_agent()["validate"](cand))
        except Exception:
            continue
    distinct = sorted(set(valid))
    if len(distinct) == 1:
        return distinct[0], "address"
    if len(distinct) > 1:
        return None, "ambiguous"
    if candidates and not valid:
        return None, "unknown"  # looked like an address, did not validate
    # 2. Exact alias, then alias as a whole phrase inside the sentence.
    norm = _normalise(query)
    if norm in ALIASES:
        return ALIASES[norm], "alias"
    hits = {}
    for alias, addr in ALIASES.items():
        if re.search(r"\b" + re.escape(alias) + r"\b", norm):
            hits.setdefault(addr, alias)
    if len(hits) == 1:
        return next(iter(hits)), "alias"
    if len(hits) > 1:
        return None, "ambiguous"
    return None, "unknown"


def _spoken_money(value):
    """TTS-friendly rounded money phrase, digits kept minimal."""
    if value is None:
        return None
    if value >= 1_000_000:
        return f"about {value / 1_000_000:.1f} million dollars of liquidity"
    if value >= 1_000:
        return f"about {round(value / 1_000)} thousand dollars of liquidity"
    return f"about {round(value)} dollars of liquidity"


_LONG_TOKEN_RE = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")


def _sanitise_reason(text):
    """Make an agent risk/hard-fail line safe to speak: drop long
    addresses, digits, symbols and markdown. The auditable numbers
    live in the structured result, not in the spoken reasons."""
    text = _LONG_TOKEN_RE.sub("a delegate address", text or "")
    text = re.sub(r"\([^)]*\)", "", text)  # drop parenthetical asides
    text = re.sub(r"[\d$%#*_`>\[\]()]", "", text)
    text = text.replace("—", ",").replace("/", " ")
    text = re.sub(r"\s+", " ", text).strip(" .,")
    # Drop dangling fragments left by removed numbers, e.g. "under k",
    # "Top- holders control . of supply" -> "Top holders control supply".
    text = re.sub(r"\b(under|over|of|is|at)\s+k\b", "", text)
    text = text.replace("- ", " ").replace(" . ", " ").replace(",", " ")
    text = re.sub(r"\s+", " ", text).strip(" .,")
    text = re.sub(r"\bcontrol of supply\b", "control a large share of supply", text)
    text = text.replace("permanent delegate a delegate address",
                        "permanent delegate")
    text = re.sub(r"\bLiquidity is under the floor\b",
                  "Liquidity is below the safety floor", text)
    text = re.sub(r"\bLiquidity slippage\b",
                  "Liquidity is thin so slippage", text)
    text = re.sub(r"\s+", " ", text).strip(" .,")
    if text:
        text = text[0].upper() + text[1:]
    return text


def _qualitative_reason(sidecar):
    """One number-free spoken reason, hard fails first."""
    for source in (sidecar.get("hard_fails") or [],
                   sidecar.get("caps") or [],
                   sidecar.get("risks") or []):
        for raw in source:
            clean = _sanitise_reason(raw)
            if len(clean) >= 20:
                return clean
    weakest = min(sidecar.get("components") or [{"name": "overall", "points": 0, "max": 1}],
                  key=lambda c: c["points"] / max(c["max"], 1))
    return f"The weakest area is {weakest['name'].lower()}"


def build_spoken_script(name, verdict, score, liquidity, sidecar):
    """Verdict first, at most 3 numbers (score, 100, liquidity),
    no symbols or markdown, ends with the not-financial-advice line."""
    label = {"PASS": "Pass", "CAUTION": "Caution", "FAIL": "Fail"}[verdict]
    sentences = [f"{label}. {name} scores {score} out of 100."]
    money = _spoken_money(liquidity)
    if money:
        sentences.append(f"It has {money}.")
    reason = _qualitative_reason(sidecar)
    if len(reason) > 150:  # cap the reason, never the advice line
        reason = reason[:150].rsplit(" ", 1)[0].rstrip(",")
    sentences.append(reason + ".")
    sentences.append("This is a risk screen, not financial advice.")
    return " ".join(sentences)


def _numbers_from_facts(facts):
    raw = {f["key"]: f.get("raw") for f in facts}
    return {
        "liquidity_usd": raw.get("liquidity_usd"),
        "holders": raw.get("holder_count"),
        "age_days": raw.get("pool_age_days"),
        "gt_score": raw.get("gt_score"),
        "top10_share_pct": raw.get("top10_share_pct"),
        "largest_non_lp_holder_pct": raw.get("largest_non_lp_holder_pct"),
        "volume_h24_usd": raw.get("volume_h24_usd"),
        "price_usd": raw.get("price_usd"),
        "exit_impact_500_pct": raw.get("exit_impact_500_pct"),
    }


def get_verdict(query, mode=None):
    """Return a structured verdict dict for a token name or address.

    mode: "fixture", "live", or None (live iff COINGECKO_API_KEY set).
    """
    if mode is None:
        mode = "live" if os.environ.get("COINGECKO_API_KEY") else "fixture"
    address, matched_by = resolve_token(query)
    if address is None:
        return {
            "verdict": "UNKNOWN", "score": None, "needs_clarification": True,
            "reason": matched_by, "token_address": None, "name": None,
            "symbol": None, "top_reasons": [], "numbers": {},
            "spoken_script": CLARIFICATION, "mode": mode,
        }
    agent = _load_agent()
    try:
        _memo, sidecar = agent["memo"].run(address, fixtures=(mode == "fixture"))
    except (agent["GateInputError"], agent["CoinGeckoError"]) as exc:
        # e.g. valid address with no fixture in demo mode, or live API error.
        spoken = (
            "I could not check that token just now, and I will not guess. "
            "In demo mode I can check Solana, Funny Money, Weird Cat, or Ant. "
            "Please try one of those, or try again later."
        )
        return {
            "verdict": "UNKNOWN", "score": None, "needs_clarification": True,
            "reason": "lookup_failed", "detail": str(exc)[:300],
            "token_address": address, "name": None, "symbol": None,
            "top_reasons": [], "numbers": {}, "spoken_script": spoken,
            "mode": mode,
        }
    numbers = _numbers_from_facts(sidecar.get("facts") or [])
    reasons = []
    for raw in (sidecar.get("hard_fails") or []) + (sidecar.get("caps") or []) \
            + (sidecar.get("risks") or []):
        clean = _sanitise_reason(raw)
        if clean and clean not in reasons:
            reasons.append(clean)
    name = sidecar.get("name") or sidecar.get("symbol") or "That token"
    return {
        "verdict": sidecar["verdict"],
        "score": sidecar["score"],
        "needs_clarification": False,
        "matched_by": matched_by,
        "token_address": address,
        "name": name,
        "symbol": sidecar.get("symbol"),
        "top_reasons": reasons[:3],
        "numbers": numbers,
        "components": sidecar.get("components"),
        "hard_fails": sidecar.get("hard_fails"),
        "as_of": sidecar.get("as_of"),
        "mode": mode,
        "spoken_script": build_spoken_script(
            name, sidecar["verdict"], sidecar["score"],
            numbers["liquidity_usd"], sidecar),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Token-risk verdict (fixture by default)")
    parser.add_argument("query", help="token name/symbol or Solana address")
    parser.add_argument("--live", action="store_true",
                        help="live mode (needs COINGECKO_API_KEY)")
    parser.add_argument("--fixture", action="store_true", help="force fixture mode")
    args = parser.parse_args(argv)
    mode = "live" if args.live else "fixture" if args.fixture else None
    print(json.dumps(get_verdict(args.query, mode=mode), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
