"""Published scoring rubric for the pre-entry gate.

The rubric is printed in every memo and documented in RUBRIC.md. Scores are
computed only from fetched facts; a missing fact scores 0 for its component
and is named as a risk. Hard FAIL rules override the numeric score.
"""


def _get(facts, key):
    for f in facts:
        if f.key == key:
            return f.raw
    return None


def _band(value, bands):
    """bands: list of (min_value, points) descending. None -> 0."""
    if value is None:
        return 0
    for minimum, points in bands:
        if value >= minimum:
            return points
    return 0


def _authority_active(value):
    """CoinGecko reports 'no' when renounced; anything else counts as active."""
    if value is None:
        return None
    return str(value).strip().lower() != "no"


def _chain_authority_active(value):
    """Chain authority fact: address = active, 'renounced' = renounced,
    None = chain check unavailable."""
    if value is None:
        return None
    return value != "renounced"


def score(facts):
    """Return dict: total, components [(name, points, max, note)], hard_fails, risks."""
    liquidity = _get(facts, "liquidity_usd")
    largest_non_lp = _get(facts, "largest_non_lp_holder_pct")
    top10 = _get(facts, "top10_share_pct")
    cg_mint_active = _authority_active(_get(facts, "mint_authority"))
    cg_freeze_active = _authority_active(_get(facts, "freeze_authority"))
    # Chain-verified authorities outrank the CoinGecko index when available.
    chain_mint_active = _chain_authority_active(_get(facts, "chain_mint_authority"))
    chain_freeze_active = _chain_authority_active(_get(facts, "chain_freeze_authority"))
    chain_checked = chain_mint_active is not None
    mint_active = chain_mint_active if chain_checked else cg_mint_active
    freeze_active = chain_freeze_active if chain_checked else cg_freeze_active
    gt = _get(facts, "gt_score")
    age = _get(facts, "pool_age_days")
    vol_liq = _get(facts, "volume_to_liquidity")
    max_range = _get(facts, "max_daily_range_pct")
    holder_count = _get(facts, "holder_count")
    chain_top1 = _get(facts, "chain_largest_holder_pct")
    chain_top10 = _get(facts, "chain_top10_holder_pct")
    permanent_delegate = _get(facts, "chain_permanent_delegate")
    transfer_hook = _get(facts, "chain_transfer_hook")
    transfer_fee_bps = _get(facts, "chain_transfer_fee_bps")
    default_state = _get(facts, "chain_default_account_state")
    pausable = _get(facts, "chain_pausable")
    impact500 = _get(facts, "exit_impact_500_pct")

    components = []
    risks = []

    pts = _band(liquidity, [(1_000_000, 25), (250_000, 20), (50_000, 14), (10_000, 8), (2_500, 3)])
    components.append(("Liquidity depth", pts, 25,
                       "main-pool reserve; thin liquidity means your exit moves the price"))
    if liquidity is None:
        risks.append("Pool liquidity not reported — exit depth unknown.")
    elif liquidity < 50_000:
        risks.append("Liquidity under $50k — slippage and exit risk are high.")

    if largest_non_lp is None:
        pts = 0
        risks.append("Holder concentration unknown — top-holder data missing, scored 0.")
    else:
        pts = _band(-largest_non_lp, [(-5, 20), (-10, 16), (-20, 10), (-35, 5)])
    components.append(("Holder concentration", pts, 20,
                       "largest non-LP holder share; one wallet should not control the float"))
    top10_for_risk = chain_top10 if chain_top10 is not None else top10
    if top10_for_risk is not None and top10_for_risk > 50:
        src = "on-chain" if chain_top10 is not None else "per CoinGecko (includes LP wallets where labeled)"
        risks.append(f"Top-10 holders control {top10_for_risk:.1f}% of supply ({src}).")
    if chain_top10 is not None and top10 is not None and abs(chain_top10 - top10) > 10:
        risks.append(f"Holder cross-check disagrees: CoinGecko top-10 {top10:.1f}% vs "
                     f"chain {chain_top10:.1f}% — chain wins.")
    if holder_count is None:
        risks.append("Holder count not reported by the API for this token.")

    if mint_active is None or freeze_active is None:
        pts = 0
        risks.append("Mint/freeze authority not reported — scored 0.")
    elif not mint_active and not freeze_active:
        pts = 20
    elif mint_active and freeze_active:
        pts = 0
        risks.append("Both mint and freeze authority are active — supply can be inflated and wallets frozen.")
    else:
        pts = 8
        risks.append("One of mint/freeze authority is still active.")
    if chain_checked:
        for label, cg_active, ch_active in (
                ("Mint", cg_mint_active, chain_mint_active),
                ("Freeze", cg_freeze_active, chain_freeze_active)):
            if cg_active is not None and cg_active != ch_active:
                risks.append(f"{label} authority cross-check disagrees: CoinGecko reports "
                             f"{'active' if cg_active else 'renounced'}, chain shows "
                             f"{'active' if ch_active else 'renounced'} — chain wins.")
    else:
        risks.append("Chain verification unavailable — authorities read from the CoinGecko "
                     "index only, not confirmed on-chain.")
    if transfer_hook == "present-inert":
        risks.append("Token-2022 transfer-hook extension present with no hook program set — "
                     "the authority can arm arbitrary transfer logic later.")
    if pausable:
        risks.append("Token-2022 pausable config present — the authority can pause all transfers.")
    if transfer_fee_bps:
        risks.append(f"Token-2022 transfer fee {transfer_fee_bps / 100:.2f}% applies to "
                     "every transfer, including your exit.")
    components.append(("Authority safety", pts, 20,
                       "mint + freeze authority renounced on-chain scores full marks "
                       "(Solana RPC; CoinGecko index only when chain check is unavailable)"))

    pts = _band(gt, [(80, 15), (60, 11), (40, 7), (20, 3)])
    components.append(("GT Score", pts, 15, "CoinGecko/GeckoTerminal composite trust score"))
    if gt is not None and gt < 40:
        risks.append(f"GT Score {gt:.1f} is low — weak pool, transaction, or holder signals.")

    pts = _band(age, [(180, 10), (90, 8), (30, 6), (7, 4), (1, 2)])
    components.append(("Pool age", pts, 10, "time the main pool has survived"))
    if age is not None and age < 7:
        risks.append(f"Main pool is only {age:.1f} days old — unproven, rug window wide open.")

    pts_vol = _band(vol_liq, [(1.0, 5), (0.3, 4), (0.1, 3), (0.02, 1)])
    if max_range is None:
        pts_range = 0
    else:
        pts_range = _band(-max_range, [(-10, 5), (-25, 3), (-50, 1)])
    components.append(("Volume & volatility", pts_vol + pts_range, 10,
                       "24h volume vs liquidity (5) + widest daily range in window (5)"))
    if max_range is not None and max_range > 50:
        risks.append(f"Widest daily range {max_range:.1f}% — violent intraday swings.")
    pchg = _get(facts, "price_change_h24_pct")
    if pchg is not None and abs(pchg) > 50:
        risks.append(f"Price moved {pchg:.1f}% in 24h — chasing momentum here is buying someone else's exit.")

    total = sum(p for _n, p, _m, _note in components)

    if impact500 is not None and impact500 > 5:
        risks.append(f"Estimated exit impact on a $500 sale is {impact500:.1f}% "
                     "(constant-product model on pool reserves) — getting out costs real money.")

    hard_fails = []
    if liquidity is not None and liquidity < 2_500:
        hard_fails.append(f"Liquidity ${liquidity:,.0f} is under the $2,500 floor — no safe exit.")
    if mint_active and liquidity is not None and liquidity < 50_000:
        hard_fails.append("Mint authority active with liquidity under $50k — supply can be inflated into a thin pool.")
    if largest_non_lp is not None and largest_non_lp > 50:
        hard_fails.append(f"Largest non-LP holder controls {largest_non_lp:.1f}% — single-wallet dump risk.")
    elif largest_non_lp is None and chain_top1 is not None and chain_top1 > 50:
        hard_fails.append(f"Largest on-chain account holds {chain_top1:.1f}% and no labeled "
                          "holder data clears it — single-wallet dump risk (chain-verified).")
    if age is not None and age < 1 and liquidity is not None and liquidity < 10_000:
        hard_fails.append("Pool under 1 day old with liquidity under $10k — classic rug setup.")
    if gt is not None and gt < 20 and liquidity is not None and liquidity < 10_000:
        hard_fails.append(f"GT Score {gt:.1f} under 20 with liquidity under $10k — every trust signal fails at once.")
    if permanent_delegate and permanent_delegate != "none":
        hard_fails.append(f"Token-2022 permanent delegate {permanent_delegate} can move or burn "
                          "any holder's tokens without consent (chain-verified).")
    if transfer_hook and transfer_hook not in ("absent", "present-inert"):
        hard_fails.append(f"Token-2022 transfer hook program {transfer_hook} runs on every "
                          "transfer — arbitrary transfer logic (chain-verified).")
    if default_state == "frozen":
        hard_fails.append("Token-2022 default account state is frozen — new holders cannot "
                          "transfer until thawed by the authority (chain-verified).")

    if hard_fails:
        verdict = "FAIL"
    elif total >= 70:
        verdict = "PASS"
    elif total >= 45:
        verdict = "CAUTION"
    else:
        verdict = "FAIL"

    caps = []
    if verdict == "PASS" and impact500 is not None and impact500 > 15:
        verdict = "CAUTION"
        caps.append(f"Verdict capped at CAUTION: estimated $500 exit impact {impact500:.1f}% "
                    "exceeds the 15% ceiling (constant-product model on pool reserves).")
    if verdict == "PASS" and transfer_fee_bps and transfer_fee_bps >= 1000:
        verdict = "CAUTION"
        caps.append(f"Verdict capped at CAUTION: Token-2022 transfer fee "
                    f"{transfer_fee_bps / 100:.2f}% taxes every exit.")

    return {"total": total, "verdict": verdict, "components": components,
            "hard_fails": hard_fails, "risks": risks, "caps": caps}


RUBRIC_TEXT = """\
Scoring (100 points, published in RUBRIC.md):
- Liquidity depth (25): main-pool reserve >= $1M = 25, >= $250k = 20, >= $50k = 14, >= $10k = 8, >= $2.5k = 3.
- Holder concentration (20): largest non-LP holder <= 5% = 20, <= 10% = 16, <= 20% = 10, <= 35% = 5. Missing data = 0.
- Authority safety (20): mint and freeze both renounced = 20, one active = 8, both active = 0. Authorities are chain-verified via Solana RPC getAccountInfo; the CoinGecko index is used only when the chain check is unavailable, and any disagreement is named with the chain winning.
- GT Score (15): >= 80 = 15, >= 60 = 11, >= 40 = 7, >= 20 = 3.
- Pool age (10): >= 180d = 10, >= 90d = 8, >= 30d = 6, >= 7d = 4, >= 1d = 2.
- Volume & volatility (10): 24h volume/liquidity >= 1x = 5, >= 0.3x = 4, >= 0.1x = 3, >= 0.02x = 1; widest daily range <= 10% = 5, <= 25% = 3, <= 50% = 1.
Verdict: >= 70 PASS, 45-69 CAUTION, < 45 FAIL.
Hard FAIL (overrides score): liquidity < $2,500; mint authority active + liquidity < $50k; largest non-LP holder > 50% (or, with no labeled holder data, largest on-chain account > 50%); pool < 1 day old + liquidity < $10k; GT Score < 20 + liquidity < $10k; Token-2022 permanent delegate set or transfer-hook program set (chain-verified); Token-2022 default account state frozen (chain-verified).
Verdict caps: estimated $500 exit impact > 15% (constant-product model on pool reserves — an estimate, not a live quote) caps the verdict at CAUTION; a Token-2022 transfer fee >= 10% also caps at CAUTION.
Missing data scores 0 and is named as a risk — the gate never guesses a number."""
