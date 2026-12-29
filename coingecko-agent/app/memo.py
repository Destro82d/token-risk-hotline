#!/usr/bin/env python3
"""Verdict-first pre-entry memo CLI.

Usage (from the coingecko-agent/ folder):
  python3 -m app.memo <token_address> [--wallet <addr>] [--fixtures] [--out <file>]

Fixture mode (no API key needed) serves captured real API responses from
app/fixtures/. Live mode reads COINGECKO_API_KEY from the environment.
The memo leads with PASS / CAUTION / FAIL, then an evidence table where every
figure names its source endpoint and field.
"""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from .chain import ChainError, FixtureChainClient, LiveChainClient
from .client import (CoinGeckoError, FixtureClient, GateInputError, LiveClient,
                     fixture_slug_for, validate_solana_address)
from .fetch import fetch_token, fetch_wallet, fmt_pct, fmt_usd
from .rubric import RUBRIC_TEXT, score

VERDICT_LINE = {
    "PASS": "Entry is defensible on the evidence below.",
    "CAUTION": "Enter only with eyes open on the named risks.",
    "FAIL": "Do not enter.",
}


def _what_would_change(result, facts):
    by_key = {f.key: f for f in facts}
    if result["hard_fails"]:
        return ("This verdict flips only when every hard-FAIL condition clears: "
                + " ".join(result["hard_fails"]))
    weakest = sorted(result["components"], key=lambda c: c[1] / c[2])[:2]
    names = ", ".join(f"{n} ({p}/{m})" for n, p, m, _ in weakest)
    liq = by_key.get("liquidity_usd")
    if result["verdict"] == "PASS":
        triggers = []
        if liq is not None and liq.raw:
            triggers.append(f"liquidity falling under $250k (now {liq.display})")
        conc = by_key.get("largest_non_lp_holder_pct")
        if conc is not None and conc.raw is not None:
            triggers.append(f"the largest non-LP holder rising above 20% (now {conc.display})")
        triggers.append("mint or freeze authority being re-enabled")
        triggers.append("a Token-2022 permanent delegate or transfer hook being armed")
        imp = by_key.get("exit_impact_500_pct")
        if imp is not None and imp.raw is not None:
            triggers.append(f"the $500 exit impact rising above 15% (now {imp.display})")
        return ("This PASS holds while the evidence holds. It would drop to CAUTION or FAIL on: "
                + "; ".join(triggers) + ".")
    return (f"The weakest components are {names}. Material improvement there — verified on fresh "
            "fetched data, not promises — is what moves this verdict up.")


def render(facts, ctx, result, wallet_facts=None, mode="live"):
    as_of = ctx["as_of"].strftime("%Y-%m-%d %H:%M UTC")
    lines = []
    lines.append(f"# Pre-entry gate: {ctx['name']} ({ctx['symbol']})")
    lines.append("")
    lines.append(f"**VERDICT: {result['verdict']}** — {VERDICT_LINE[result['verdict']]} "
                 f"Score {result['total']}/100.")
    lines.append("")
    lines.append(f"- Token: `{ctx['address']}` (Solana)")
    lines.append(f"- As of: {as_of} · Mode: {mode} · Data: CoinGecko API + Solana RPC")
    lines.append("")
    if result.get("caps"):
        lines.append("## Verdict caps")
        lines.append("")
        for c in result["caps"]:
            lines.append(f"- {c}")
        lines.append("")
    if result["hard_fails"]:
        lines.append("## Hard FAIL triggers")
        lines.append("")
        for h in result["hard_fails"]:
            lines.append(f"- {h}")
        lines.append("")
    lines.append("## Score breakdown")
    lines.append("")
    lines.append("| Component | Points | Why |")
    lines.append("|---|---|---|")
    for name, pts, maximum, note in result["components"]:
        lines.append(f"| {name} | {pts}/{maximum} | {note} |")
    lines.append(f"| **Total** | **{result['total']}/100** | |")
    lines.append("")
    lines.append("## Evidence (every figure sourced)")
    lines.append("")
    lines.append("| Figure | Value | Source |")
    lines.append("|---|---|---|")
    for f in facts:
        lines.append(f"| {f.label} | {f.display} | `{f.source}` |")
    lines.append("")
    by_key = {f.key: f for f in facts}
    chain = ctx.get("chain")
    lines.append("## Chain verification (Solana RPC, direct)")
    lines.append("")
    if chain and chain.get("mint"):
        mint = chain["mint"]
        lines.append(f"- Program: {'Token-2022' if mint['is_token_2022'] else 'SPL Token'} "
                     f"(`{mint['program_id']}`)")
        lines.append(f"- Mint authority: {by_key['chain_mint_authority'].display} · "
                     f"Freeze authority: {by_key['chain_freeze_authority'].display}")
        ext_names = by_key["chain_extensions"].raw or []
        lines.append(f"- Token-2022 extensions: {', '.join(ext_names) if ext_names else 'none'}")
        if by_key["chain_permanent_delegate"].raw not in (None, "none"):
            lines.append(f"- Permanent delegate: {by_key['chain_permanent_delegate'].display} "
                         "— can move or burn any holder's tokens")
        if by_key["chain_transfer_hook"].raw not in (None, "absent"):
            lines.append(f"- Transfer hook: {by_key['chain_transfer_hook'].display}")
        if by_key["chain_transfer_fee_bps"].raw:
            lines.append(f"- Transfer fee: {by_key['chain_transfer_fee_bps'].display} on every transfer")
        if by_key["chain_default_account_state"].raw not in (None, "absent"):
            lines.append(f"- Default account state: {by_key['chain_default_account_state'].display}")
        if chain.get("holders"):
            h = chain["holders"]
            lines.append(f"- Largest on-chain account: {fmt_pct(h['top1_pct'])} of supply · "
                         f"top-10: {fmt_pct(h['top10_pct'])} · "
                         f"{h['nonzero_accounts']:,} nonzero accounts "
                         f"(via {chain['holders_method']}; includes pool vaults)")
        else:
            lines.append("- Holder cross-check: chain check unavailable (public RPC throttled "
                         "the holder calls) — CoinGecko holder data stands alone, named as a gap")
        for d in ctx.get("chain_disagreements", []):
            lines.append(f"- Cross-check: {d}")
        if not ctx.get("chain_disagreements"):
            if chain.get("holders"):
                lines.append("- Cross-check: CoinGecko index and chain agree on authorities and "
                             "holder concentration (within 10 points on top-10 share)")
            else:
                lines.append("- Cross-check: CoinGecko index and chain agree on mint/freeze "
                             "authorities (holder cross-check unavailable, see above)")
    else:
        lines.append("- Chain check unavailable — authorities and holders are read from the "
                     "CoinGecko index only and are NOT confirmed on-chain. The rubric scores "
                     "conservatively on that basis.")
    lines.append("")
    lines.append("## Exit reality check (estimated)")
    lines.append("")
    lines.append("Estimated exit impact (constant-product model on pool reserves — an "
                 "estimate, not a live quote; concentrated-liquidity pools will differ):")
    lines.append("")
    lines.append("| Exit size | Estimated price impact |")
    lines.append("|---|---|")
    for exit_usd in (100, 500, 1000):
        f = by_key.get(f"exit_impact_{exit_usd}_pct")
        lines.append(f"| ${exit_usd:,} | {f.display if f else 'not reported'} |")
    ms = by_key.get("max_safe_exit_usd")
    lines.append("")
    lines.append(f"Max exit at ≤2% impact (model): {ms.display if ms else 'not reported'}. "
                 "A $500 exit impact above 15% caps the verdict at CAUTION.")
    lines.append("")
    if result["risks"]:
        lines.append("## Risks")
        lines.append("")
        for r in result["risks"]:
            lines.append(f"- {r}")
        lines.append("")
    if ctx.get("comparables"):
        lines.append("## Comparables (screened Solana pools, good GT Score, by 24h volume)")
        lines.append("")
        lines.append("| Pool | Liquidity | 24h volume | 24h change |")
        lines.append("|---|---|---|---|")
        for c in ctx["comparables"]:
            short = f" ({c['address'][:6]}…)" if c.get("address") else ""
            lines.append(f"| {c['name']}{short} | {fmt_usd(c['reserve_in_usd'])} | "
                         f"{fmt_usd(c['volume_h24_usd'])} | {fmt_pct(c['price_change_h24_pct'])} |")
        lines.append("")
        lines.append(f"Source: `{ctx['comparables_source']}`")
        lines.append("")
    if wallet_facts:
        lines.append("## Wallet context (read-only)")
        lines.append("")
        wby = {f.key: f for f in wallet_facts}
        exposure = wby.get("wallet_exposure_usd")
        if exposure is not None and exposure.raw:
            unreal = wby.get("wallet_token_unrealized_pnl_usd")
            pct = wby.get("wallet_exposure_pct")
            pct_txt = f" ({pct.display} of the wallet)" if pct is not None and pct.raw is not None else ""
            unreal_txt = (f" Unrealized PnL on this position: {unreal.display} — at risk with it."
                          if unreal is not None and unreal.raw is not None else "")
            if result["verdict"] == "FAIL":
                lead = (f"**Your exposure if this FAILs: {exposure.display}{pct_txt}.** "
                        "The gate says do not enter; this is the amount already at risk "
                        "if the token goes to zero.")
            else:
                lead = (f"**Your exposure: {exposure.display}{pct_txt}** in this token — "
                        "the full amount is gone if it goes to zero, whatever the verdict.")
            lines.append(lead + unreal_txt)
            lines.append("")
        lines.append("| Figure | Value | Source |")
        lines.append("|---|---|---|")
        for f in wallet_facts:
            lines.append(f"| {f.label} | {f.display} | `{f.source}` |")
        lines.append("")
    lines.append("## What would change this verdict")
    lines.append("")
    lines.append(_what_would_change(result, facts))
    lines.append("")
    lines.append("## Rubric")
    lines.append("")
    lines.append("```")
    lines.append(RUBRIC_TEXT)
    lines.append("```")
    lines.append("")
    if ctx.get("errors"):
        lines.append("## Data gaps")
        lines.append("")
        for e in ctx["errors"]:
            lines.append(f"- {e}")
        lines.append("")
    lines.append("---")
    lines.append("Data by CoinGecko API and Solana RPC (public endpoint). Scores, verdicts and "
                 "exit-impact estimates are computed by this gate, not CoinGecko fields. "
                 "This gate is a risk screen, not financial advice; "
                 "it never invents a number — missing data is shown as 'not reported' and scored 0.")
    return "\n".join(lines) + "\n"


def run(address, wallet=None, fixtures=False, tier="pro"):
    address = validate_solana_address(address)
    if wallet:
        wallet = validate_solana_address(wallet, label="wallet address")
    if fixtures:
        slug = fixture_slug_for(address)
        if slug is None:
            raise GateInputError(
                f"no captured demo data for {address} — fixture mode covers "
                "only the demo tokens in app/fixtures/; run without --fixtures "
                "and with COINGECKO_API_KEY set to check any Solana token live.")
        client = FixtureClient(slug)
        as_of = (datetime.fromisoformat(client.captured_at.replace("Z", "+00:00"))
                 if client.captured_at else datetime.now(timezone.utc))
        mode = f"fixtures ({slug}, captured {client.captured_at})"
        try:
            chain_client = FixtureChainClient(slug)
        except ChainError:
            chain_client = None
    else:
        client = LiveClient(tier=tier)
        as_of = datetime.now(timezone.utc)
        mode = f"live-{tier}"
        chain_client = LiveChainClient()
    facts, ctx = fetch_token(client, address, as_of=as_of, chain_client=chain_client)
    result = score(facts)
    price_fact = next((f for f in facts if f.key == "price_usd"), None)
    wallet_facts = (fetch_wallet(client, wallet, token_address=address,
                                 token_price_usd=price_fact.raw if price_fact else None,
                                 token_symbol=ctx.get("symbol"))
                    if wallet else None)
    memo = render(facts, ctx, result, wallet_facts, mode=mode)
    sidecar = {
        "token_address": address,
        "name": ctx.get("name"),
        "symbol": ctx.get("symbol"),
        "mode": mode,
        "as_of": ctx["as_of"].isoformat(),
        "verdict": result["verdict"],
        "verdict_line": VERDICT_LINE[result["verdict"]],
        "score": result["total"],
        "hard_fails": result["hard_fails"],
        "caps": result.get("caps", []),
        "chain": {
            "status": (ctx.get("chain") or {}).get("status", "unavailable"),
            "holders_method": (ctx.get("chain") or {}).get("holders_method"),
            "disagreements": ctx.get("chain_disagreements", []),
        },
        "risks": result["risks"],
        "what_would_change": _what_would_change(result, facts),
        "components": [{"name": n, "points": p, "max": m} for n, p, m, _ in result["components"]],
        "facts": [f.to_dict() for f in facts],
        "wallet_address": wallet,
        "wallet_facts": [f.to_dict() for f in wallet_facts] if wallet_facts else [],
        "comparables": ctx.get("comparables", []),
        "errors": ctx.get("errors", []),
    }
    return memo, sidecar


def main(argv=None):
    parser = argparse.ArgumentParser(description="Pre-entry gate memo for a Solana token")
    parser.add_argument("token_address")
    parser.add_argument("--wallet", default=None, help="optional Solana wallet for read-only context")
    parser.add_argument("--fixtures", action="store_true", help="offline mode using captured fixtures")
    parser.add_argument("--out", default=None, help="write memo to this file (default: stdout)")
    args = parser.parse_args(argv)
    try:
        memo, sidecar = run(args.token_address, wallet=args.wallet, fixtures=args.fixtures)
    except (CoinGeckoError, GateInputError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if args.out:
        out = Path(args.out)
        try:
            out.write_text(memo)
            out.with_suffix(".facts.json").write_text(json.dumps(sidecar, indent=2))
        except OSError as e:
            print(f"error: could not write {out} ({e.strerror or e}) — "
                  "check the path and try again.", file=sys.stderr)
            return 1
        print(f"wrote {out} (verdict {sidecar['verdict']}, score {sidecar['score']}/100)")
    else:
        print(memo)
    return 0


if __name__ == "__main__":
    sys.exit(main())
