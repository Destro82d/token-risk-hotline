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
  alias-map tokens below, always labelled as captured demo data.
- live: when ``COINGECKO_API_KEY`` (Pro/Analyst) and/or
  ``COINGECKO_DEMO_API_KEY`` (free Demo) is set, or ``mode="live"``
  is passed explicitly. Tiers are tried in order Pro, then Demo;
  a tier whose key is expired/rejected (or whose endpoints all fail)
  falls through to the next, and finally — for the demo tokens only —
  to clearly labelled captured fixture data. A degraded live result
  (token unidentified, no price/liquidity) is never presented as a
  live verdict. Non-demo tokens with no live data return an honest
  could-not-check clarification instead of a fabricated score.

Unknown or ambiguous input returns a spoken clarification prompt.
This module never guesses which token a caller meant.
"""
import argparse
import copy
import difflib
import json
import os
import re
import sys
import threading
import time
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

# Canonical spoken names for the demo aliases (filler + confirmation).
ALIAS_DISPLAY = {
    "solana": "Solana", "sol": "Solana", "wsol": "Solana",
    "wrapped sol": "Solana", "funny money": "Funny Money",
    "funny": "Funny Money", "weird cat": "Weird Cat",
    "weirdcat": "Weird Cat", "ant": "Ant",
}
# Common speech-to-text mishearings (Indian-English accent included):
# heard phrase -> canonical alias. Exact-phrase matches only, so these
# never fire on unrelated sentences.
MISHEARINGS = {
    "salana": "solana", "solano": "solana", "so lana": "solana",
    "sol anna": "solana", "soul ana": "solana", "solana coin": "solana",
    "wired cat": "weird cat", "word cat": "weird cat",
    "weird cad": "weird cat", "weird cut": "weird cat",
    "fanny money": "funny money", "funny mony": "funny money",
    "funny mani": "funny money", "honey money": "funny money",
    "aunt": "ant", "and": "ant", "end": "ant", "ants": "ant",
}
_FILLER_WORDS = {"check", "please", "token", "coin", "what", "about",
                 "is", "how", "risky", "the", "a", "an", "for", "me",
                 "tell", "give", "verdict", "on", "of"}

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
    # 3. Known STT mishearings as a whole phrase ("check wired cat").
    stripped = _strip_fillers(norm)
    if stripped in MISHEARINGS:
        return ALIASES[MISHEARINGS[stripped]], "mishearing"
    for heard, canonical in MISHEARINGS.items():
        if len(heard) > 3 and re.search(r"\b" + re.escape(heard) + r"\b", norm):
            return ALIASES[canonical], "mishearing"
    # 4. High-confidence fuzzy match only; medium confidence is left
    # for the caller-confirmation flow (fuzzy_candidate), never guessed.
    cand = fuzzy_candidate(query)
    if cand and cand["confidence"] >= 0.86:
        return cand["address"], "fuzzy"
    return None, "unknown"


def _strip_fillers(norm):
    return " ".join(w for w in norm.split() if w not in _FILLER_WORDS)


def fuzzy_candidate(query):
    """Best fuzzy demo-token match for a misheard name, or None.

    Returns {address, name, alias, confidence}. Confidence >= 0.86 is
    acted on directly (announced in the filler so the caller can
    interrupt); 0.62-0.86 must be confirmed with the caller first.
    Short names (ant/sol) are excluded: edit distance is meaningless
    there, exact/mishearing rules cover them."""
    if not query or not isinstance(query, str):
        return None
    stripped = _strip_fillers(_normalise(query))
    if not stripped or len(stripped) < 4:
        return None
    words = stripped.split()
    windows = {stripped}
    for n in (1, 2):
        for i in range(len(words) - n + 1):
            windows.add(" ".join(words[i:i + n]))
    best = None
    for alias in ("solana", "funny money", "weird cat"):
        for window in windows:
            ratio = difflib.SequenceMatcher(None, window, alias).ratio()
            if best is None or ratio > best["confidence"]:
                best = {"address": ALIASES[alias],
                        "name": ALIAS_DISPLAY[alias], "alias": alias,
                        "confidence": round(ratio, 3)}
    if best and best["confidence"] >= 0.62:
        return best
    return None


def display_name_for(query):
    """Spoken name for the checking filler, or None if unidentified."""
    address, _how = resolve_token(query)
    if address:
        for alias, addr in ALIASES.items():
            if addr == address and alias in ALIAS_DISPLAY:
                return ALIAS_DISPLAY[alias]
        return "that token"
    cand = fuzzy_candidate(query)
    return cand["name"] if cand else None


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


def _share_phrase(pct):
    """Qualitative spoken share for a holder percentage. The exact
    figure stays in the structured result; speech keeps at most the
    score, 100 and liquidity as numbers."""
    if pct is not None and pct > 50:
        return "more than half the supply"
    return "a large share of the supply"


def _holder_spoken_reason(text):
    """Clean spoken sentence for a holder-risk line, or None.

    The generic digit-stripping below garbles these: "Largest
    on-chain account holds 62.4% and no labeled holder data clears
    it" became "holds and no labeled holder data clears it". Map
    each holder shape the rubric emits to a natural, TTS-friendly
    sentence instead (no digits, symbols or LP/API jargon)."""
    raw = text or ""
    pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", raw)
    pct = float(pct_match.group(1)) if pct_match else None
    if re.search(r"largest on-chain account holds", raw, re.I):
        return ("A single on-chain account holds "
                f"{_share_phrase(pct)}, and no labeled holder data "
                "clears it, so one wallet could dump the price")
    if re.search(r"largest non-LP holder controls", raw, re.I):
        return ("The largest holder controls "
                f"{_share_phrase(pct)}, so one wallet could dump "
                "the price")
    if re.search(r"top-?10 holders control", raw, re.I):
        return f"The top ten holders control {_share_phrase(pct)}"
    if re.search(r"holder concentration unknown", raw, re.I):
        return ("Holder concentration is unknown because top-holder "
                "data is missing")
    if re.search(r"holder cross-check disagrees", raw, re.I):
        return ("Holder data sources disagree, so the on-chain "
                "figures were used")
    if re.search(r"holder count not reported", raw, re.I):
        return "The holder count was not reported for this token"
    return None


def _sanitise_reason(text):
    """Make an agent risk/hard-fail line safe to speak: drop long
    addresses, digits, symbols and markdown. The auditable numbers
    live in the structured result, not in the spoken reasons."""
    holder = _holder_spoken_reason(text)
    if holder:
        return holder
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


# Verdict cache: judges/demo callers re-ask the same demo tokens, and
# a live fetch takes seconds. TTL keeps numbers honest (default 5 min
# live, 1 h fixture); per-key lock stops a stampede of duplicate
# fetches when several callers ask at once.
_cache = {}
_cache_locks = {}
_cache_guard = threading.Lock()


def _cache_ttl(mode):
    try:
        return float(os.environ.get("HOTLINE_VERDICT_CACHE_SECONDS")
                     or (300 if mode == "live" else 3600))
    except ValueError:
        return 300.0


def cache_stats():
    with _cache_guard:
        return {"entries": len(_cache)}


def configured_data_mode():
    """Health label for the configured data chain. Names tiers only,
    never key values."""
    tiers = []
    if os.environ.get("COINGECKO_API_KEY"):
        tiers.append("live-pro")
    if os.environ.get("COINGECKO_DEMO_API_KEY"):
        tiers.append("live-demo")
    if not tiers:
        return "fixture"
    return "+".join(tiers + ["fixture-fallback"])


def _live_tiers():
    tiers = []
    if os.environ.get("COINGECKO_API_KEY"):
        tiers.append("pro")
    if os.environ.get("COINGECKO_DEMO_API_KEY"):
        tiers.append("demo")
    return tiers


# Tier cooldown (pass 13): the Analyst key expired 2026-12-31, so
# every uncached check was paying a doomed Pro attempt (seconds of
# judge-facing latency) before falling through to Demo. A tier that
# just failed or returned degraded data is skipped for a cooldown
# window (default 15 min, HOTLINE_TIER_COOLDOWN_SECONDS) instead of
# being retried on every token. Success clears the cooldown, and a
# cooled tier is still tried when it is the only live path left for
# a non-demo token, so cooldown never removes the last chance.
_tier_cooldown_until = {}
_tier_cooldown_lock = threading.Lock()


def _tier_cooldown_seconds():
    try:
        return float(os.environ.get("HOTLINE_TIER_COOLDOWN_SECONDS")
                     or 900)
    except ValueError:
        return 900.0


def _tier_in_cooldown(tier, now=None):
    now = time.monotonic() if now is None else now
    with _tier_cooldown_lock:
        until = _tier_cooldown_until.get(tier)
        if until is not None and now >= until:
            del _tier_cooldown_until[tier]
            return False
        return until is not None


def _mark_tier_failed(tier):
    with _tier_cooldown_lock:
        _tier_cooldown_until[tier] = (time.monotonic()
                                      + _tier_cooldown_seconds())


def _mark_tier_ok(tier):
    with _tier_cooldown_lock:
        _tier_cooldown_until.pop(tier, None)


def _is_degraded(sidecar):
    """True when a live run got no usable CoinGecko data: token
    unidentified and no price/liquidity, with endpoint errors. An
    expired key looks exactly like this (chain RPC still answers, so
    the rubric would otherwise emit a fake low score for "unknown").
    A named token with partial data is NOT degraded."""
    if not (sidecar.get("errors") or []):
        return False
    if (sidecar.get("name") or "unknown") != "unknown":
        return False
    raw = {f["key"]: f.get("raw") for f in sidecar.get("facts") or []}
    return raw.get("price_usd") is None and raw.get("liquidity_usd") is None


def _run_chain(address, mode, runner=None):
    """Run the data chain for one address.

    Returns (sidecar, data_mode, fallback_reason). runner(address,
    fixtures, tier) -> sidecar is injectable for tests; the default
    calls the vendored agent. Raises the last live error when no
    tier and no fixture can answer."""
    if runner is None:
        agent = _load_agent()
        def runner(addr, fixtures, tier):
            return agent["memo"].run(addr, fixtures=fixtures,
                                     tier=tier)[1]
    if mode == "fixture":
        return runner(address, True, "pro"), "fixture", None
    tiers = _live_tiers() or ["pro"]
    failures = []
    last_exc = None
    is_demo = address in set(ALIASES.values())
    for idx, tier in enumerate(tiers):
        if _tier_in_cooldown(tier):
            # Skip a just-failed tier unless it is the last live
            # path for a token with no fixture to fall back to.
            later_live = any(not _tier_in_cooldown(t)
                             for t in tiers[idx + 1:])
            if later_live or is_demo:
                failures.append(
                    f"live-{tier} skipped (cooldown after earlier "
                    "failure)")
                continue
        try:
            sidecar = runner(address, False, tier)
        except Exception as exc:  # key missing/rejected, network, ...
            last_exc = exc
            _mark_tier_failed(tier)
            failures.append(f"live-{tier} unavailable")
            continue
        if _is_degraded(sidecar):
            _mark_tier_failed(tier)
            failures.append(f"live-{tier} returned no usable data")
            continue
        _mark_tier_ok(tier)
        return sidecar, f"live-{tier}", ("; ".join(failures) or None)
    if address in set(ALIASES.values()):
        sidecar = runner(address, True, "pro")
        return sidecar, "fixture-fallback", "; ".join(failures)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("; ".join(failures) or "live data unavailable")


def get_verdict(query, mode=None):
    """Return a structured verdict dict for a token name or address.

    mode: "fixture", "live", or None (live iff a CoinGecko key is set).
    Successful verdicts are cached per (mode, address); clarification
    results never are. Result carries cached + latency_ms."""
    if mode is None:
        mode = "live" if _live_tiers() else "fixture"
    address, _how = resolve_token(query)
    if address is None:
        result = _get_verdict_uncached(query, mode)
        result.update(cached=False, latency_ms=0)
        return result
    key = (mode, address)
    with _cache_guard:
        lock = _cache_locks.setdefault(key, threading.Lock())
    with lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < _cache_ttl(mode):
            result = copy.deepcopy(hit[1])
            result.update(cached=True, latency_ms=0, matched_by=_how)
            return result
        started = time.monotonic()
        result = _get_verdict_uncached(query, mode)
        result["latency_ms"] = round((time.monotonic() - started) * 1000)
        result["cached"] = False
        if not result.get("needs_clarification"):
            with _cache_guard:
                _cache[key] = (time.monotonic(), copy.deepcopy(result))
        return result


def warm_cache(names=("Solana", "Funny Money", "Weird Cat", "Ant")):
    """Pre-fetch demo verdicts so the first judge call is instant.
    Best-effort: failures are swallowed, cache just stays cold."""
    warmed = []
    for name in names:
        try:
            result = get_verdict(name)
            if not result.get("needs_clarification"):
                warmed.append(name)
        except Exception:
            pass
    return warmed


def _get_verdict_uncached(query, mode):
    address, matched_by = resolve_token(query)
    if address is None:
        cand = fuzzy_candidate(query) if matched_by == "unknown" else None
        return {
            "verdict": "UNKNOWN", "score": None, "needs_clarification": True,
            "reason": matched_by, "token_address": None, "name": None,
            "symbol": None, "top_reasons": [], "numbers": {},
            "candidate": cand,
            "spoken_script": CLARIFICATION, "mode": mode,
        }
    agent = _load_agent()
    try:
        sidecar, data_mode, fallback_reason = _run_chain(address, mode)
    except (agent["GateInputError"], agent["CoinGeckoError"],
            RuntimeError) as exc:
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
            "mode": mode, "data_mode": "unavailable", "fallback": False,
        }
    numbers = _numbers_from_facts(sidecar.get("facts") or [])
    reasons = []
    for raw in (sidecar.get("hard_fails") or []) + (sidecar.get("caps") or []) \
            + (sidecar.get("risks") or []):
        clean = _sanitise_reason(raw)
        if clean and clean not in reasons:
            reasons.append(clean)
    name = sidecar.get("name") or sidecar.get("symbol") or "That token"
    script = build_spoken_script(
        name, sidecar["verdict"], sidecar["score"],
        numbers["liquidity_usd"], sidecar)
    if data_mode == "fixture-fallback":
        script = ("Live data is unavailable right now, so this uses "
                  "captured demo data, not live numbers. " + script)
    elif data_mode == "fixture":
        script = "Using captured demo data, not live numbers. " + script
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
        "mode": data_mode,
        "data_mode": data_mode,
        "fallback": data_mode == "fixture-fallback",
        "fallback_reason": fallback_reason,
        "spoken_script": script,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Token-risk verdict (fixture by default)")
    parser.add_argument("query", help="token name/symbol or Solana address")
    parser.add_argument("--live", action="store_true",
                        help="live mode (Pro key, then Demo key, then labelled fixture)")
    parser.add_argument("--fixture", action="store_true", help="force fixture mode")
    args = parser.parse_args(argv)
    mode = "live" if args.live else "fixture" if args.fixture else None
    print(json.dumps(get_verdict(args.query, mode=mode), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
