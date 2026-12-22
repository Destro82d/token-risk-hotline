"""Fetch layer: turns CoinGecko responses into source-tagged facts.

Every fact carries the endpoint and field it came from. Derived figures
(ratios, ages, ranges) name the fields they were computed from. A field the
API returns as null, or an endpoint that fails, becomes an explicit
"not reported" fact — never a guessed number.
"""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from .chain import fetch_chain

NETWORK = "solana"


def _f(value):
    """Parse an API numeric (often a string) to float, else None."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fmt_usd(v):
    if v is None:
        return "not reported"
    if abs(v) >= 1_000_000:
        return f"${v:,.0f}"
    if abs(v) >= 1:
        return f"${v:,.2f}"
    if abs(v) >= 0.01:
        return f"${v:.4f}".rstrip("0").rstrip(".")
    return f"${v:.8f}".rstrip("0").rstrip(".")


def fmt_pct(v):
    return "not reported" if v is None else f"{v:.2f}%"


def fmt_num(v):
    return "not reported" if v is None else f"{v:,.4g}"


class Fact:
    def __init__(self, key, label, raw, display, source):
        self.key = key
        self.label = label
        self.raw = raw
        self.display = display
        self.source = source

    def to_dict(self):
        return {"key": self.key, "label": self.label, "raw": self.raw,
                "display": self.display, "source": self.source}


def _d(value):
    """Dict-or-empty: API fields sometimes arrive as lists; never crash on shape."""
    return value if isinstance(value, dict) else {}


def _attrs(body):
    return _d(_d(_d(body).get("data")).get("attributes"))


def pick_base_pool(pools_body, address):
    """Largest-reserve pool where the token is the base token."""
    best = None
    _pools = _d(pools_body).get("data")
    for pool in _pools if isinstance(_pools, list) else []:
        if not isinstance(pool, dict):
            continue
        rel = pool.get("relationships") if isinstance(pool.get("relationships"), dict) else {}
        base = rel.get("base_token") if isinstance(rel.get("base_token"), dict) else {}
        data = base.get("data") if isinstance(base.get("data"), dict) else {}
        bt = data.get("id")
        if not isinstance(bt, str) or not bt.endswith(address):
            continue
        reserve = _f(_d(pool.get("attributes")).get("reserve_in_usd")) or 0.0
        if best is None or reserve > best[0]:
            best = (reserve, pool)
    return best[1] if best else None


def exit_impact_pct(reserve_usd, exit_usd):
    """Constant-product price impact for selling exit_usd of the token.

    Model: the pool's USD reserve splits 50/50 by value at spot, so the
    quote side holds reserve/2. Selling tokens worth X at spot moves the
    price by X / (reserve/2 + X). This is an estimate from pool reserves,
    not a live quote; concentrated-liquidity pools will differ.
    """
    if not reserve_usd:
        return None
    return exit_usd / (reserve_usd / 2.0 + exit_usd) * 100.0


def _chain_facts(chain, cg):
    """Build source-tagged facts from a chain.fetch_chain result.

    cg carries the CoinGecko-side values used for cross-checks:
    {mint_authority, freeze_authority, top10_share_pct, holder_count}.
    Returns (facts, disagreements).
    """
    facts = []
    disagreements = []
    status = chain["status"] if chain else "unavailable"
    mint = (chain or {}).get("mint")
    holders = (chain or {}).get("holders")
    rpc = "Solana RPC"
    facts.append(Fact("chain_check_status", "Chain verification status", status,
                      status if status != "unavailable" else "chain check unavailable",
                      f"{rpc} getAccountInfo + holder calls"))
    if not mint:
        for key, label in (
                ("chain_program", "Token program (on-chain)"),
                ("chain_mint_authority", "Mint authority (on-chain)"),
                ("chain_freeze_authority", "Freeze authority (on-chain)"),
                ("chain_decimals", "Decimals (on-chain)"),
                ("chain_supply_ui", "Supply (on-chain, UI units)"),
                ("chain_permanent_delegate", "Permanent delegate (Token-2022)"),
                ("chain_transfer_hook", "Transfer hook (Token-2022)"),
                ("chain_transfer_fee_bps", "Transfer fee (Token-2022)"),
                ("chain_default_account_state", "Default account state (Token-2022)"),
                ("chain_pausable", "Pausable (Token-2022)"),
                ("chain_extensions", "Token-2022 extensions"),
                ("chain_largest_holder_pct", "Largest holder share (on-chain)"),
                ("chain_top10_holder_pct", "Top-10 holder share (on-chain)"),
                ("chain_holder_accounts", "Nonzero token accounts (on-chain)"),
                ("chain_holders_method", "Chain holder method")):
            facts.append(Fact(key, label, None, "chain check unavailable",
                              f"{rpc}: not verified"))
        return facts, disagreements

    program = "Token-2022" if mint["is_token_2022"] else "SPL Token"
    facts.append(Fact("chain_program", "Token program (on-chain)", program, program,
                      f"{rpc} getAccountInfo → result.value.owner ({mint['program_id']})"))

    def authority_fact(key, label, addr, cg_val, field):
        raw = addr if addr else "renounced"
        display = addr if addr else "renounced (null on-chain)"
        facts.append(Fact(key, label, raw, display,
                          f"{rpc} getAccountInfo → result.value.data.parsed.info.{field}"))
        cg_active = None if cg_val is None else str(cg_val).strip().lower() != "no"
        chain_active = bool(addr)
        if cg_active is not None and cg_active != chain_active:
            disagreements.append(
                f"{label}: CoinGecko index reports "
                f"{'active' if cg_active else 'renounced'}, chain shows "
                f"{'active (' + addr + ')' if chain_active else 'renounced'} — chain wins.")
        return chain_active

    authority_fact("chain_mint_authority", "Mint authority (on-chain)",
                   mint["mint_authority"], cg.get("mint_authority"), "mintAuthority")
    authority_fact("chain_freeze_authority", "Freeze authority (on-chain)",
                   mint["freeze_authority"], cg.get("freeze_authority"), "freezeAuthority")

    facts.append(Fact("chain_decimals", "Decimals (on-chain)", mint["decimals"],
                      "not reported" if mint["decimals"] is None else str(mint["decimals"]),
                      f"{rpc} getAccountInfo → result.value.data.parsed.info.decimals"))
    facts.append(Fact("chain_supply_ui", "Supply (on-chain, UI units)", mint["supply_ui"],
                      fmt_num(mint["supply_ui"]),
                      f"derived: {rpc} getAccountInfo → info.supply / 10^decimals"))

    ext = mint["extensions"]
    ext_names = sorted(ext.keys())
    facts.append(Fact("chain_extensions", "Token-2022 extensions", ext_names,
                      ", ".join(ext_names) if ext_names else "none",
                      f"{rpc} getAccountInfo → result.value.data.parsed.info.extensions[].extension"))

    delegate = _d(ext.get("permanentDelegate")).get("delegate")
    facts.append(Fact("chain_permanent_delegate", "Permanent delegate (Token-2022)",
                      delegate if delegate else "none",
                      delegate if delegate else "none",
                      f"{rpc} getAccountInfo → info.extensions[permanentDelegate].state.delegate"))
    hook = _d(ext.get("transferHook")) or None
    if hook is None:
        hook_raw, hook_display = "absent", "no transfer hook extension"
    elif hook.get("programId"):
        hook_raw, hook_display = hook["programId"], f"hook program {hook['programId']}"
    else:
        hook_raw, hook_display = "present-inert", "extension present, no hook program set (authority can arm it)"
    facts.append(Fact("chain_transfer_hook", "Transfer hook (Token-2022)", hook_raw, hook_display,
                      f"{rpc} getAccountInfo → info.extensions[transferHook].state.programId"))
    fee_cfg = _d(ext.get("transferFeeConfig"))
    fee_bps = None
    newer = _d(fee_cfg.get("newerTransferFee"))
    if newer.get("transferFeeBasisPoints") is not None:
        fee_bps = int(newer["transferFeeBasisPoints"])
    facts.append(Fact("chain_transfer_fee_bps", "Transfer fee (Token-2022)", fee_bps,
                      "no transfer fee extension" if fee_bps is None else f"{fee_bps / 100:.2f}%",
                      f"{rpc} getAccountInfo → info.extensions[transferFeeConfig].state.newerTransferFee.transferFeeBasisPoints"))
    default_state = _d(ext.get("defaultAccountState")).get("accountState")
    facts.append(Fact("chain_default_account_state", "Default account state (Token-2022)",
                      default_state if default_state else "absent",
                      default_state if default_state else "no default-state extension",
                      f"{rpc} getAccountInfo → info.extensions[defaultAccountState].state.accountState"))
    pausable = "pausableConfig" in ext
    facts.append(Fact("chain_pausable", "Pausable (Token-2022)", pausable,
                      "yes — authority can pause transfers" if pausable else "no",
                      f"{rpc} getAccountInfo → info.extensions[pausableConfig]"))

    method = (chain or {}).get("holders_method")
    if holders:
        src = (f"{rpc} {method} → account amounts / mint supply"
               if method == "getTokenLargestAccounts" else
               f"{rpc} getProgramAccounts (mint memcmp, amount slice) → account amounts / mint supply")
        facts.append(Fact("chain_largest_holder_pct", "Largest holder share (on-chain)",
                          holders["top1_pct"], fmt_pct(holders["top1_pct"]), src))
        facts.append(Fact("chain_top10_holder_pct", "Top-10 holder share (on-chain)",
                          holders["top10_pct"], fmt_pct(holders["top10_pct"]), src))
        facts.append(Fact("chain_holder_accounts", "Nonzero token accounts (on-chain)",
                          holders["nonzero_accounts"],
                          f"{holders['nonzero_accounts']:,}", src))
        facts.append(Fact("chain_holders_method", "Chain holder method", method, method,
                          f"{rpc} {method}"))
        cg_top10 = cg.get("top10_share_pct")
        if (cg_top10 is not None and holders["top10_pct"] is not None
                and abs(holders["top10_pct"] - cg_top10) > 10):
            disagreements.append(
                f"Top-10 holder share: CoinGecko reports {cg_top10:.1f}%, chain shows "
                f"{holders['top10_pct']:.1f}% — chain wins.")
        if cg.get("holder_count") is None and holders["nonzero_accounts"]:
            disagreements.append(
                f"CoinGecko reports no holder data; chain shows "
                f"{holders['nonzero_accounts']:,} nonzero token accounts.")
    else:
        for key, label in (("chain_largest_holder_pct", "Largest holder share (on-chain)"),
                           ("chain_top10_holder_pct", "Top-10 holder share (on-chain)"),
                           ("chain_holder_accounts", "Nonzero token accounts (on-chain)"),
                           ("chain_holders_method", "Chain holder method")):
            facts.append(Fact(key, label, None, "chain check unavailable",
                              f"{rpc}: holder calls unavailable (see Data gaps)"))
    return facts, disagreements


def fetch_token(client, address, as_of=None, chain_client=None):
    """Fetch everything the rubric needs. Returns (facts, context).

    context holds raw pieces the rubric and memo need beyond the fact list
    (pool object, comparables, errors, chain result). Missing endpoints are
    recorded in context['errors'] and surfaced as 'not reported' facts.
    When chain_client is given, direct Solana RPC verification facts are
    appended and cross-checked against the CoinGecko index values.
    """
    if as_of is None:
        as_of = datetime.now(timezone.utc)
    facts = []
    ctx = {"address": address, "as_of": as_of, "errors": [], "comparables": []}

    _errors_lock = threading.Lock()

    def get(name, path, params=None):
        try:
            return client.get(path, params)
        except Exception as e:  # CoinGeckoError or fixture miss
            with _errors_lock:
                ctx["errors"].append(f"{name}: {e}")
            return None

    price_ep = f"onchain/simple/networks/{NETWORK}/token_price/{address}"
    info_ep = f"onchain/networks/{NETWORK}/tokens/{address}/info"
    token_ep = f"onchain/networks/{NETWORK}/tokens/{address}"
    holders_ep = f"onchain/networks/{NETWORK}/tokens/{address}/top_holders"
    pools_ep = f"onchain/networks/{NETWORK}/tokens/{address}/pools"
    mega_ep = "onchain/pools/megafilter"

    # Voice latency: every independent call fires at once (5 CoinGecko
    # endpoints + comparables + Solana RPC chain check) instead of
    # sequentially. Same data, same facts — wall time drops from the
    # sum of all calls to roughly the slowest one.
    _pool = ThreadPoolExecutor(max_workers=8)
    _futures = {
        "price": _pool.submit(get, "price", price_ep,
                              {"include_market_cap": "true",
                               "include_24hr_vol": "true"}),
        "info": _pool.submit(get, "info", info_ep),
        "token": _pool.submit(get, "token", token_ep,
                              {"include": "top_pools"}),
        "holders": _pool.submit(get, "holders", holders_ep),
        "pools": _pool.submit(get, "pools", pools_ep, {"page": "1"}),
        "comparables": _pool.submit(
            get, "comparables", mega_ep,
            {"networks": NETWORK, "checks": "good_gt_score",
             "sort": "h24_volume_usd_desc", "page": "1"}),
    }
    _chain_future = (_pool.submit(fetch_chain, chain_client, address)
                     if chain_client is not None else None)
    price_body = _futures["price"].result()
    info_body = _futures["info"].result()
    token_body = _futures["token"].result()
    holders_body = _futures["holders"].result()
    pools_body = _futures["pools"].result()

    info = _attrs(info_body)
    token = _attrs(token_body)
    price_attrs = _attrs(price_body)

    ctx["name"] = info.get("name") or token.get("name") or "unknown"
    ctx["symbol"] = info.get("symbol") or token.get("symbol") or "?"

    price = _f(_d(price_attrs.get("token_prices")).get(address))
    if price is None:
        price = _f(token.get("price_usd"))
        price_src = f"{token_ep} → data.attributes.price_usd"
    else:
        price_src = f"{price_ep} → data.attributes.token_prices[{address}]"
    facts.append(Fact("price_usd", "Price (USD)", price, fmt_usd(price), price_src))

    mcap = _f(token.get("market_cap_usd"))
    facts.append(Fact("market_cap_usd", "Market cap", mcap, fmt_usd(mcap),
                      f"{token_ep} → data.attributes.market_cap_usd"))
    fdv = _f(token.get("fdv_usd"))
    facts.append(Fact("fdv_usd", "Fully diluted valuation", fdv, fmt_usd(fdv),
                      f"{token_ep} → data.attributes.fdv_usd"))

    pool = pick_base_pool(pools_body, address)
    ctx["pool"] = pool
    pool_attrs = (pool.get("attributes") or {}) if pool else {}
    if pool is None and pools_body is not None:
        ctx["errors"].append(
            "pools: no Solana pool found with this token as the base token — "
            "liquidity, pool-age and exit checks cannot run (the token may be "
            "unlisted, brand-new, or not a tradable mint)")
    if price_body is None and info_body is None and token_body is None:
        ctx["errors"].append(
            "token: CoinGecko returned no data for this address on Solana — "
            "check it is a Solana mint address (not a wallet or pool address) "
            "and that the token is indexed")
    pool_name = pool_attrs.get("name")
    facts.append(Fact("base_pool", "Main pool (token as base)", pool_name,
                      pool_name or "not reported",
                      f"{pools_ep} → largest data[].attributes.reserve_in_usd with base_token = token"))

    liquidity = _f(pool_attrs.get("reserve_in_usd"))
    facts.append(Fact("liquidity_usd", "Pool liquidity (reserve)", liquidity, fmt_usd(liquidity),
                      f"{pools_ep} → data[].attributes.reserve_in_usd (main pool)"))

    vol24 = _f(_d(pool_attrs.get("volume_usd")).get("h24"))
    facts.append(Fact("volume_h24_usd", "Pool volume, 24h", vol24, fmt_usd(vol24),
                      f"{pools_ep} → data[].attributes.volume_usd.h24 (main pool)"))

    pchg24 = _f(_d(pool_attrs.get("price_change_percentage")).get("h24"))
    facts.append(Fact("price_change_h24_pct", "Price change, 24h", pchg24, fmt_pct(pchg24),
                      f"{pools_ep} → data[].attributes.price_change_percentage.h24 (main pool)"))

    created_raw = pool_attrs.get("pool_created_at")
    age_days = None
    if created_raw:
        try:
            created = datetime.fromisoformat(str(created_raw).replace("Z", "+00:00"))
            age_days = (as_of - created).total_seconds() / 86400.0
        except ValueError:
            age_days = None
    if age_days is None:
        age_display = "not reported"
    elif age_days < 1:
        age_display = f"{age_days * 24:.1f} hours"
    else:
        age_display = f"{age_days:,.1f} days"
    facts.append(Fact("pool_age_days", "Main pool age", age_days, age_display,
                      f"derived: as-of time minus {pools_ep} → data[].attributes.pool_created_at ({created_raw})"))

    gt = _f(info.get("gt_score"))
    facts.append(Fact("gt_score", "GT Score", gt, fmt_num(gt),
                      f"{info_ep} → data.attributes.gt_score"))
    facts.append(Fact("gt_verified", "GT verified", info.get("gt_verified"),
                      "not reported" if info.get("gt_verified") is None else str(info.get("gt_verified")),
                      f"{info_ep} → data.attributes.gt_verified"))

    for key, label in (("mint_authority", "Mint authority"), ("freeze_authority", "Freeze authority")):
        val = info.get(key)
        facts.append(Fact(key, label, val, "not reported" if val is None else str(val),
                          f"{info_ep} → data.attributes.{key} ('no' = renounced)"))

    holders_info = _d(info.get("holders"))
    _hc = _f(holders_info.get("count"))
    hcount = int(_hc) if _hc is not None else None
    facts.append(Fact("holder_count", "Holder count", hcount,
                      "not reported" if hcount is None else f"{hcount:,}",
                      f"{info_ep} → data.attributes.holders.count"))
    dist = _d(holders_info.get("distribution_percentage"))
    top10 = _f(dist.get("top_10"))
    facts.append(Fact("top10_share_pct", "Top-10 holder share", top10, fmt_pct(top10),
                      f"{info_ep} → data.attributes.holders.distribution_percentage.top_10"))

    _raw_holders = _attrs(holders_body).get("holders")
    holders_list = [h for h in _raw_holders if isinstance(h, dict)] \
        if isinstance(_raw_holders, list) else []
    non_lp = [h for h in holders_list if str(h.get("label") or "").upper() != "LP"]
    largest_non_lp = _f(non_lp[0].get("percentage")) if non_lp else None
    facts.append(Fact("largest_non_lp_holder_pct", "Largest non-LP holder share", largest_non_lp,
                      fmt_pct(largest_non_lp),
                      f"{holders_ep} → data.attributes.holders[0].percentage excluding label 'LP' "
                      f"({len(holders_list)} holders returned)"))
    lp_share = sum(_f(h.get("percentage")) or 0.0 for h in holders_list
                   if str(h.get("label") or "").upper() == "LP")
    facts.append(Fact("lp_holder_share_pct", "LP-labeled holder share (in top list)",
                      lp_share if holders_list else None,
                      fmt_pct(lp_share) if holders_list else "not reported",
                      f"derived: sum of {holders_ep} → holders[].percentage where label = 'LP'"))

    dev_pct = _f(info.get("developer_holding_percentage"))
    facts.append(Fact("developer_holding_pct", "Developer holding share", dev_pct, fmt_pct(dev_pct),
                      f"{info_ep} → data.attributes.developer_holding_percentage"))

    # OHLCV on the main base pool (price series is the base token's).
    ohlcv_rows = []
    if pool:
        pool_addr = pool_attrs.get("address")
        ohlcv_ep = f"onchain/networks/{NETWORK}/pools/{pool_addr}/ohlcv/day"
        ohlcv_body = get("ohlcv", ohlcv_ep, {"aggregate": "1", "limit": "30"})
        _ohlcv = _attrs(ohlcv_body).get("ohlcv_list")
        ohlcv_rows = _ohlcv if isinstance(_ohlcv, list) else []
        ctx["ohlcv_endpoint"] = ohlcv_ep
    ctx["ohlcv_rows"] = ohlcv_rows

    max_range_pct = None
    vol_trend_ratio = None
    if ohlcv_rows:
        ranges = []
        vols = []
        for row in ohlcv_rows:
            if not isinstance(row, (list, tuple)) or len(row) < 6:
                continue
            high, low, close = _f(row[2]), _f(row[3]), _f(row[4])
            if close and high is not None and low is not None:
                ranges.append((high - low) / close * 100.0)
            vol = _f(row[5])
            if vol is not None:
                vols.append(vol)
        max_range_pct = max(ranges) if ranges else None
        if len(vols) >= 4:
            recent = sum(vols[:3]) / 3.0
            prior = sum(vols[3:]) / len(vols[3:])
            vol_trend_ratio = (recent / prior) if prior else None
    facts.append(Fact("ohlcv_days", "Daily candles available", len(ohlcv_rows) or None,
                      (f"{len(ohlcv_rows)} day" if len(ohlcv_rows) == 1 else f"{len(ohlcv_rows)} days")
                      if ohlcv_rows else "not reported",
                      f"{ctx.get('ohlcv_endpoint', 'ohlcv')} → data.attributes.ohlcv_list length"))
    facts.append(Fact("max_daily_range_pct", "Widest daily range (window)", max_range_pct,
                      fmt_pct(max_range_pct),
                      "derived: max (high-low)/close across ohlcv_list rows"))
    facts.append(Fact("volume_trend_ratio", "Volume trend (recent 3d vs prior avg)", vol_trend_ratio,
                      "not reported" if vol_trend_ratio is None else f"{vol_trend_ratio:.2f}x",
                      "derived: mean volume of newest 3 ohlcv_list rows / mean of the rest"))

    vol_liq = (vol24 / liquidity) if (vol24 is not None and liquidity) else None
    facts.append(Fact("volume_to_liquidity", "24h volume / liquidity", vol_liq,
                      "not reported" if vol_liq is None else f"{vol_liq:.2f}x",
                      "derived: volume_h24_usd / liquidity_usd (both from main pool)"))

    # Exit reality check: constant-product impact estimates from pool reserves.
    for exit_usd in (100, 500, 1000):
        impact = exit_impact_pct(liquidity, exit_usd)
        facts.append(Fact(f"exit_impact_{exit_usd}_pct",
                          f"Estimated exit impact, ${exit_usd:,}", impact,
                          fmt_pct(impact),
                          "derived: constant-product model impact = X/(reserve/2 + X) "
                          "on main-pool reserve_in_usd (estimate, not a live quote)"))
    max_safe = (0.02 / 0.98) * (liquidity / 2.0) if liquidity else None
    facts.append(Fact("max_safe_exit_usd", "Max exit at ≤2% impact (model)", max_safe,
                      fmt_usd(max_safe),
                      "derived: constant-product model, X = 0.02/0.98 × reserve/2 "
                      "on main-pool reserve_in_usd (estimate, not a live quote)"))

    # Comparables: screened Solana pools with good GT Score (megafilter).
    # Fetched in parallel above; collected here.
    mega_body = _futures["comparables"].result()
    # Comparables screen: pools under 7 days old are excluded — their 24h
    # change figures are computed off a near-zero base and mislead (observed
    # live: a same-day pool reporting a 2.6-billion-percent change).
    # Pools are deduped by base token (largest pool per base token wins) so
    # five SOL/USDC pools cannot crowd out every other comparable, and the
    # majors (wrapped SOL, USDC, USDT) are excluded unless the gated token
    # is itself one of them.
    MAJORS = {"So11111111111111111111111111111111111111112",
              "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
              "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}
    best_by_base = {}
    _mega = _d(mega_body).get("data")
    for p in _mega if isinstance(_mega, list) else []:
        if not isinstance(p, dict):
            continue
        a = _d(p.get("attributes"))
        created_raw = a.get("pool_created_at")
        if created_raw:
            try:
                created = datetime.fromisoformat(str(created_raw).replace("Z", "+00:00"))
            except ValueError:
                continue
            if (as_of - created).total_seconds() < 7 * 86400:
                continue
        base_id = _d(_d(_d(p.get("relationships")).get("base_token")).get("data")).get("id")
        if not isinstance(base_id, str):
            base_id = ""
        base_token = base_id.split("_", 1)[1] if "_" in base_id else base_id
        if base_token in MAJORS and address not in MAJORS:
            continue
        comp = {
            "name": a.get("name"),
            "address": a.get("address"),
            "base_token": base_token or None,
            "reserve_in_usd": _f(a.get("reserve_in_usd")),
            "volume_h24_usd": _f(_d(a.get("volume_usd")).get("h24")),
            "price_change_h24_pct": _f(_d(a.get("price_change_percentage")).get("h24")),
        }
        key = base_token or comp["address"]
        prev = best_by_base.get(key)
        if prev is None or (comp["reserve_in_usd"] or 0) > (prev["reserve_in_usd"] or 0):
            best_by_base[key] = comp
    comps = sorted(best_by_base.values(),
                   key=lambda c: c["volume_h24_usd"] or 0, reverse=True)[:5]
    ctx["comparables"] = comps
    ctx["comparables_source"] = (f"{mega_ep}?networks={NETWORK}&checks=good_gt_score"
                                 "&sort=h24_volume_usd_desc → data[].attributes "
                                 "(pools under 7 days old excluded; deduped by "
                                 "base token, largest pool kept; SOL/USDC/USDT "
                                 "majors excluded unless the gated token is one)")

    # Direct Solana RPC verification layer (chain wins over the index).
    ctx["chain"] = None
    ctx["chain_disagreements"] = []
    if chain_client is not None:
        chain = _chain_future.result()
        ctx["chain"] = chain
        cg = {"mint_authority": info.get("mint_authority"),
              "freeze_authority": info.get("freeze_authority"),
              "top10_share_pct": top10, "holder_count": hcount}
        chain_facts, disagreements = _chain_facts(chain, cg)
        facts.extend(chain_facts)
        ctx["chain_disagreements"] = disagreements
        for e in chain["errors"]:
            ctx["errors"].append(f"chain: {e}")
    else:
        facts.append(Fact("chain_check_status", "Chain verification status",
                          "unavailable", "chain check unavailable",
                          "Solana RPC: no chain client supplied"))

    _pool.shutdown(wait=False)
    return facts, ctx


def fetch_wallet(client, wallet_address, token_address=None, token_price_usd=None,
                 token_symbol=None):
    """Optional read-only wallet context. Returns facts (may be empty on error).

    With token_address set, also reports the wallet's position in the gated
    token: balance, value, realized/unrealized PnL on that token, and the
    exposure line (the amount gone if the token goes to zero). When the API
    returns no value_usd for a holding, the value is computed as
    balance x token price and the source says so — never guessed.
    """
    facts = []
    bal_ep = f"onchain/wallets/{wallet_address}/balances"
    pnl_ep = f"onchain/wallets/{wallet_address}/pnl"
    total = None
    token_entry = None
    try:
        bal = _attrs(client.get(bal_ep, {"networks": NETWORK}))
        total = _f(bal.get("total_value_usd"))
        facts.append(Fact("wallet_total_value_usd", "Wallet total value (priced holdings)",
                          total, fmt_usd(total),
                          f"{bal_ep}?networks={NETWORK} → data.attributes.total_value_usd"))
        facts.append(Fact("wallet_holdings_count", "Wallet holdings count", bal.get("total_holdings"),
                          "not reported" if bal.get("total_holdings") is None else str(bal.get("total_holdings")),
                          f"{bal_ep}?networks={NETWORK} → data.attributes.total_holdings"))
        if token_address:
            for entry in bal.get("balances") or []:
                if isinstance(entry, dict) and entry.get("address") == token_address:
                    token_entry = entry
                    break
    except Exception as e:
        facts.append(Fact("wallet_error", "Wallet balances", None, "not reported", f"{bal_ep}: {e}"))
    token_stats = None
    try:
        pnl = _attrs(client.get(pnl_ep, {"networks": NETWORK}))
        realized = _f(pnl.get("total_realized_pnl_usd"))
        facts.append(Fact("wallet_realized_pnl_usd", "Wallet realized PnL (all tokens)",
                          realized, fmt_usd(realized),
                          f"{pnl_ep}?networks={NETWORK} → data.attributes.total_realized_pnl_usd"))
        unrealized = _f(pnl.get("total_unrealized_pnl_usd"))
        facts.append(Fact("wallet_unrealized_pnl_usd", "Wallet unrealized PnL (all tokens)",
                          unrealized, fmt_usd(unrealized),
                          f"{pnl_ep}?networks={NETWORK} → data.attributes.total_unrealized_pnl_usd"))
        if token_address:
            for entry in pnl.get("token_stats") or []:
                if isinstance(entry, dict) and entry.get("address") == token_address:
                    token_stats = entry
                    break
    except Exception as e:
        facts.append(Fact("wallet_pnl_error", "Wallet PnL", None, "not reported", f"{pnl_ep}: {e}"))
    if token_address:
        sym = token_symbol or "token"
        balance = _f(token_entry.get("balance")) if token_entry else 0.0
        facts.append(Fact(
            "wallet_token_balance", f"Wallet balance of {sym}", balance,
            f"{balance:,.2f} {sym}" if balance else f"0 {sym} (not held)",
            f"{bal_ep}?networks={NETWORK} → data.attributes.balances[address={token_address}].balance"))
        api_value = _f(token_entry.get("value_usd")) if token_entry else None
        if api_value is not None:
            value, value_source = api_value, (
                f"{bal_ep}?networks={NETWORK} → data.attributes.balances[address={token_address}].value_usd")
        elif balance and token_price_usd:
            value = balance * token_price_usd
            value_source = (f"computed: balances[address={token_address}].balance x "
                            f"token price_usd (API value_usd not reported for this holding)")
        else:
            value, value_source = None, f"{bal_ep}?networks={NETWORK} → balances value_usd (not reported)"
        facts.append(Fact("wallet_token_value_usd", f"Wallet position value in {sym}",
                          value, fmt_usd(value), value_source))
        facts.append(Fact("wallet_exposure_usd", f"Exposure if {sym} goes to zero",
                          value, fmt_usd(value),
                          "position value above — the full amount is at risk if the token fails"))
        denom = (total + value) if (total is not None and value is not None) else None
        pct = (value / denom * 100.0) if denom else None
        facts.append(Fact("wallet_exposure_pct", "Exposure share of wallet",
                          pct, fmt_pct(pct),
                          "computed: position value / (priced wallet total + position value)"))
        t_real = _f(token_stats.get("realized_pnl_usd")) if token_stats else None
        facts.append(Fact("wallet_token_realized_pnl_usd", f"Realized PnL on {sym}",
                          t_real, fmt_usd(t_real),
                          f"{pnl_ep}?networks={NETWORK} → data.attributes.token_stats[address={token_address}].realized_pnl_usd"))
        t_unreal = _f(token_stats.get("unrealized_pnl_usd")) if token_stats else None
        facts.append(Fact("wallet_token_unrealized_pnl_usd", f"Unrealized PnL on {sym}",
                          t_unreal, fmt_usd(t_unreal),
                          f"{pnl_ep}?networks={NETWORK} → data.attributes.token_stats[address={token_address}].unrealized_pnl_usd"))
    return facts
