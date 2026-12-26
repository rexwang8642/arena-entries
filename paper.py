"""Neon Hyper-Churn V1 — Liquidity-Aware Multi-Venue Crazy-Trading Strategy.

Design goals:
- Trade aggressively every single hour (~500 simultaneous Long/Short positions across
  Binance, Hyperliquid, and IBKR US-equity proxies; ~600+ fills per rebalance).
- Push ~96.5% post-cost gross utilization while keeping net market delta near 0%
  (dollar-neutral within every venue and liquidity tier) so random market moves do
  not prematurely trip the 3% drawdown elimination line.
- Cap each order's nonlinear market impact using live impact_bps_per_million so
  hundreds of hourly fills cost only ~6-10 bps total per rebalance instead of burning
  through drawdown on thin coins.
- Strictly honor paper v1 protocol: stdlib-only, exact Decimal math, quote freshness
  0 <= now_ms - as_of_ms <= 60000, IBKR proxy validation, close_only protection,
  and deterministic fallback on synthetic fixtures.
"""

from __future__ import annotations

import json
import sys
from decimal import ROUND_DOWN, Decimal, InvalidOperation, localcontext

ONE = Decimal("1")
ONE_BP = Decimal("0.0001")
PER_MILLION = Decimal("0.000001")
MIN_PRICE = Decimal("1e-18")
MAX_NUM = Decimal("1e18")
QTY_STEP = Decimal("0.000001")
ONE_SHARE = Decimal("1")

TARGET_GROSS_RATIO = Decimal("0.965")
SAFETY_GROSS_CEIL = Decimal("0.988")
MAX_TOTAL_POSITIONS = 500
TIER3_ROTATE_FRACTION = Decimal("0.5")  # Rotate half of Tier-3 every hour (close + fresh open)
MAX_SINGLE_IMPACT_BPS = Decimal("4.5")  # Cap single-order nonlinear impact <= ~4.5 bps


def parse_dec(raw) -> Decimal | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        val = Decimal(raw)
    except InvalidOperation:
        return None
    if not val.is_finite():
        return None
    return val


def parse_rate(raw, allow_empty: bool = False) -> Decimal | None:
    if raw is None or raw == "":
        return Decimal("0") if allow_empty else None
    val = parse_dec(raw)
    if val is None or val < 0 or val >= Decimal("10000"):
        return None
    return val


def is_fresh_base(q: dict, now_ms: int) -> bool:
    if not isinstance(q, dict):
        return False
    stamp = q.get("as_of_ms")
    if type(stamp) is not int or stamp <= 0 or not 0 <= now_ms - stamp <= 60_000:
        return False
    price = parse_dec(q.get("price"))
    if price is None or not (MIN_PRICE <= price < MAX_NUM):
        return False
    fee = parse_rate(q.get("fee_bps"))
    slip = parse_rate(q.get("slippage_bps"))
    imp = parse_rate(q.get("impact_bps_per_million"), allow_empty=True)
    if fee is None or slip is None or imp is None:
        return False
    underlying = q.get("underlying")
    if not isinstance(underlying, str) or not underlying:
        return False
    return True


def validate_book(raw_quotes: list[dict], now_ms: int) -> tuple[dict[str, dict], dict[str, dict]]:
    quotes = {q["instrument"]: q for q in raw_quotes}
    if len(quotes) != len(raw_quotes) or not all(quotes):
        raise ValueError("duplicate or empty instrument")

    direct: dict[str, dict] = {}
    for key, q in quotes.items():
        if not is_fresh_base(q, now_ms):
            continue
        if (
            q.get("venue") in ("binance", "hyperliquid")
            and not q.get("mapped_instrument")
            and q.get("price_source", "") in ("", "datahub")
        ):
            direct[key] = q

    book: dict[str, dict] = dict(direct)
    for key, q in quotes.items():
        if key in direct or not is_fresh_base(q, now_ms):
            continue
        if q.get("venue") != "ibkr":
            continue
        ps = q.get("price_source", "")
        mapped = q.get("mapped_instrument", "")
        if ps not in ("ibkr", "proxy") or not mapped:
            continue
        ref = direct.get(mapped)
        if ref is None or ref.get("underlying") != q.get("underlying"):
            continue
        if ps == "proxy":
            if parse_dec(q["price"]) != parse_dec(ref["price"]) or q["as_of_ms"] != ref["as_of_ms"]:
                continue
        book[key] = q
    return book, direct


def compute_recent_signal(inst: str, recent_marks: dict | None, current_price: Decimal) -> Decimal:
    """Short-term mean-reversion tilt from optional 25h recent_marks (-1..+1)."""
    if not isinstance(recent_marks, dict):
        return Decimal("0")
    frames = recent_marks.get(inst)
    if not isinstance(frames, list) or len(frames) < 2:
        return Decimal("0")
    first_p = parse_dec(frames[0].get("price")) if isinstance(frames[0], dict) else None
    if first_p is None or first_p <= 0:
        return Decimal("0")
    ret = (current_price - first_p) / first_p
    if ret > Decimal("0.002"):
        return Decimal("-1")
    if ret < Decimal("-0.002"):
        return Decimal("1")
    return Decimal("0")


def quantize_qty(signed_usd: Decimal, price: Decimal, venue: str) -> Decimal:
    if signed_usd == 0 or price <= 0:
        return Decimal("0")
    step = ONE_SHARE if (venue == "ibkr" and abs(signed_usd) >= price * Decimal("2")) else QTY_STEP
    raw_qty = (abs(signed_usd) / price).quantize(step, ROUND_DOWN)
    if raw_qty <= 0 or raw_qty >= MAX_NUM:
        return Decimal("0")
    return -raw_qty if signed_usd < 0 else raw_qty


def simulate_cost_and_gross(
    desired_qtys: dict[str, Decimal],
    old_qtys: dict[str, Decimal],
    book: dict[str, dict],
) -> tuple[Decimal, Decimal]:
    total_cost = Decimal("0")
    gross = Decimal("0")
    for inst in set(desired_qtys.keys()) | set(old_qtys.keys()):
        q = book[inst]
        price = Decimal(q["price"])
        new_qty = desired_qtys.get(inst, Decimal("0"))
        old_qty = old_qtys.get(inst, Decimal("0"))
        delta = new_qty - old_qty
        if delta != 0:
            ref_notional = abs(delta) * price
            slip = Decimal(q["slippage_bps"]) * ONE_BP
            imp_bps = Decimal(q.get("impact_bps_per_million") or "0")
            imp = imp_bps * ONE_BP * ref_notional * PER_MILLION
            adj = slip + imp
            if adj >= ONE:
                return Decimal("1e30"), Decimal("1e30")
            fill_price = price * (ONE + adj if delta > 0 else ONE - adj)
            fee = abs(delta * fill_price) * Decimal(q["fee_bps"]) * ONE_BP
            total_cost += fee + ref_notional * adj
        if new_qty != 0:
            gross += abs(new_qty) * price
    return total_cost, gross


def max_notional_for_quote(q: dict, default_cap: Decimal) -> Decimal:
    imp_bps = Decimal(q.get("impact_bps_per_million") or "0")
    if imp_bps <= 0:
        return default_cap
    # impact_bps * notional / 1e6 <= MAX_SINGLE_IMPACT_BPS  =>  notional <= MAX_SINGLE_IMPACT_BPS * 1e6 / imp_bps
    cap = (MAX_SINGLE_IMPACT_BPS * Decimal("1000000")) / imp_bps
    return min(default_cap, max(Decimal("1200"), cap))


def build_dollar_targets(
    book: dict[str, dict],
    old_qtys: dict[str, Decimal],
    equity: Decimal,
    now_ms: int,
    recent_marks: dict | None,
) -> dict[str, Decimal]:
    hour_bucket = now_ms // 3_600_000
    phase = Decimal("1") if hour_bucket % 2 == 0 else Decimal("-1")

    openable = [k for k, q in book.items() if not q.get("close_only")]
    if not openable:
        # Fallback: preserve existing holdings if nothing new is openable
        return {k: old_qtys[k] * Decimal(book[k]["price"]) for k in old_qtys}

    # Tiny synthetic fixture fallback (e.g. input.json with < 10 quotes)
    if len(openable) < 10:
        ordered = sorted(openable)
        n = len(ordered)
        per_usd = (equity * Decimal("0.50")) / Decimal(n)
        out: dict[str, Decimal] = {}
        for idx, inst in enumerate(ordered):
            sign = phase if idx % 2 == 0 else -phase
            out[inst] = sign * per_usd
        return out

    # Partition openable universe into 3 liquidity tiers across all venues
    def sort_key(inst: str):
        q = book[inst]
        slip = Decimal(q["slippage_bps"])
        imp = Decimal(q.get("impact_bps_per_million") or "0")
        fee = Decimal(q["fee_bps"])
        return (slip, imp, fee, inst)

    tier1: list[str] = []  # deep: slip <= 1 and imp <= 20
    tier2: list[str] = []  # mid:  imp <= 120
    tier3_pool: list[str] = []  # thin & micro long-tail

    for inst in sorted(openable, key=sort_key):
        q = book[inst]
        slip = Decimal(q["slippage_bps"])
        imp = Decimal(q.get("impact_bps_per_million") or "0")
        if slip <= ONE and imp <= Decimal("20"):
            tier1.append(inst)
        elif imp <= Decimal("120"):
            tier2.append(inst)
        else:
            tier3_pool.append(inst)

    tier2 = tier2[:110]
    slots_for_t3 = max(0, MAX_TOTAL_POSITIONS - len(tier1) - len(tier2))
    if len(tier3_pool) <= slots_for_t3:
        tier3 = tier3_pool
    else:
        # Split tier3 into a core-flipping half + an hourly-rotating half across the whole long tail
        rot_n = int(Decimal(slots_for_t3) * TIER3_ROTATE_FRACTION)
        core_n = slots_for_t3 - rot_n
        core = tier3_pool[:core_n]
        rest = tier3_pool[core_n:]
        offset = (hour_bucket * rot_n) % len(rest) if rest else 0
        rotated = [rest[(offset + i) % len(rest)] for i in range(min(rot_n, len(rest)))]
        tier3 = core + rotated

    target_gross = equity * TARGET_GROSS_RATIO
    budgets = [
        (tier1, target_gross * Decimal("0.56"), equity * Decimal("0.045")),
        (tier2, target_gross * Decimal("0.26"), equity * Decimal("0.012")),
        (tier3, target_gross * Decimal("0.18"), equity * Decimal("0.0025")),
    ]

    raw_dollars: dict[str, Decimal] = {}

    for tier_idx, (symbols, tier_budget, single_cap) in enumerate(budgets):
        if not symbols or tier_budget <= 0:
            continue
        # Group by venue so each venue stays dollar-neutral within each tier
        by_venue: dict[str, list[str]] = {}
        for inst in symbols:
            v = book[inst]["venue"]
            by_venue.setdefault(v, []).append(inst)

        # Compute liquidity-aware raw capacity per symbol
        caps = {inst: max_notional_for_quote(book[inst], single_cap) for inst in symbols}
        total_cap = sum(caps.values())
        if total_cap <= 0:
            continue
        scale = min(ONE, tier_budget / total_cap)

        for venue, v_syms in by_venue.items():
            # Assign signs with hourly active wave-flip + optional recent_marks tilt
            longs: list[tuple[str, Decimal]] = []
            shorts: list[tuple[str, Decimal]] = []
            for i, inst in enumerate(v_syms):
                q = book[inst]
                price = Decimal(q["price"])
                sig = compute_recent_signal(inst, recent_marks, price)
                # Wave pattern:
                # - Even-index symbols flip every hour (cross-zero frenzy!)
                # - Odd-index symbols flip every 2 hours & modulate size +/-20% every hour
                if i % 2 == 0:
                    base_sign = phase if (i // 2) % 2 == 0 else -phase
                    size_mult = Decimal("1.00")
                else:
                    phase2 = Decimal("1") if (hour_bucket // 2) % 2 == 0 else Decimal("-1")
                    base_sign = phase2 if (i // 2) % 2 == 0 else -phase2
                    size_mult = Decimal("1.15") if hour_bucket % 2 == 0 else Decimal("0.85")
                if sig != 0 and tier_idx == 0:
                    # Slight real-signal sizing boost when aligned
                    size_mult *= Decimal("1.10") if sig == base_sign else Decimal("0.90")
                amt = caps[inst] * scale * size_mult
                if base_sign > 0:
                    longs.append((inst, amt))
                else:
                    shorts.append((inst, amt))

            # Balance long and short dollar totals within each venue for strict delta-neutrality
            sum_l = sum(a for _, a in longs)
            sum_s = sum(a for _, a in shorts)
            if sum_l > 0 and sum_s > 0:
                target_side = (sum_l + sum_s) / Decimal("2")
                l_scale = target_side / sum_l
                s_scale = target_side / sum_s
                for inst, amt in longs:
                    raw_dollars[inst] = min(caps[inst], amt * l_scale)
                for inst, amt in shorts:
                    raw_dollars[inst] = -min(caps[inst], amt * s_scale)
            else:
                for inst, amt in longs:
                    raw_dollars[inst] = min(caps[inst], amt)
                for inst, amt in shorts:
                    raw_dollars[inst] = -min(caps[inst], amt)

    # Top up unused budget into deep Tier-1 symbols (while keeping exact L/S neutrality)
    used_gross = sum(abs(v) for v in raw_dollars.values())
    shortfall = target_gross - used_gross
    if shortfall > equity * Decimal("0.01") and tier1:
        t1_longs = [k for k in tier1 if raw_dollars.get(k, Decimal("0")) > 0]
        t1_shorts = [k for k in tier1 if raw_dollars.get(k, Decimal("0")) < 0]
        if t1_longs and t1_shorts:
            side_add = shortfall / Decimal("2")
            for side_list, sign in ((t1_longs, ONE), (t1_shorts, -ONE)):
                headroom = {
                    k: max(Decimal("0"), max_notional_for_quote(book[k], equity * Decimal("0.06")) - abs(raw_dollars[k]))
                    for k in side_list
                }
                total_hr = sum(headroom.values())
                if total_hr > 0:
                    ratio = min(ONE, side_add / total_hr)
                    for k in side_list:
                        raw_dollars[k] += sign * headroom[k] * ratio

    return raw_dollars


def decide(snapshot: dict) -> dict:
    if snapshot["version"] != 1:
        raise ValueError("unsupported paper version")
    account = snapshot["account"]
    now_ms = snapshot["now_ms"]
    equity = parse_dec(account["equity"])
    if equity is None or equity <= 0:
        raise ValueError("positive equity required")

    book, direct = validate_book(snapshot["quotes"], now_ms)

    # Validate every existing holding strictly
    old_qtys: dict[str, Decimal] = {}
    for pos in account["positions"]:
        key = pos["instrument"]
        quote = book.get(key)
        if quote is None:
            raise ValueError(f"missing fresh holding quote: {key}")
        if any(pos.get(f, "") != quote.get(f, "") for f in ("mapped_instrument", "price_source")):
            raise ValueError(f"holding source changed: {key}")
        if key not in direct and quote.get("venue") != "ibkr":
            raise ValueError(f"invalid holding venue: {key}")
        q_val = parse_dec(pos.get("quantity"))
        if key in old_qtys or q_val is None or q_val == 0:
            raise ValueError(f"invalid holding quantity: {key}")
        old_qtys[key] = q_val

    with localcontext() as ctx:
        ctx.prec = 80
        raw_dollars = build_dollar_targets(
            book=book,
            old_qtys=old_qtys,
            equity=equity,
            now_ms=now_ms,
            recent_marks=snapshot.get("recent_marks"),
        )

        # Enforce close_only constraint on any existing held close_only position
        for inst, old_q in old_qtys.items():
            if book[inst].get("close_only"):
                raw_dollars.pop(inst, None)  # Implicitly close to 0 safely

        scale = ONE
        desired_qtys: dict[str, Decimal] = {}
        for _ in range(6):
            desired_qtys = {}
            for inst, signed_usd in raw_dollars.items():
                q = book[inst]
                qty = quantize_qty(signed_usd * scale, Decimal(q["price"]), q["venue"])
                if qty != 0:
                    desired_qtys[inst] = qty
            cost, gross = simulate_cost_and_gross(desired_qtys, old_qtys, book)
            post_equity = equity - cost
            if post_equity <= 0:
                scale *= Decimal("0.5")
                continue
            ceil = post_equity * SAFETY_GROSS_CEIL
            if gross <= ceil:
                break
            scale = scale * (post_equity * TARGET_GROSS_RATIO) / gross

        targets = [
            {"instrument": inst, "quantity": format(qty, "f")}
            for inst, qty in sorted(desired_qtys.items())
            if qty != 0
        ]
        if not targets:
            raise ValueError("no valid targets generated")
        return {"targets": targets}


if __name__ == "__main__":
    print(json.dumps(decide(json.load(sys.stdin)), separators=(",", ":"), allow_nan=False))
