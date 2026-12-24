"""Aurabit Challenge V3 Stress-Boundary Strategy:
- Pushes ~98.5% post-cost gross leverage (razor-close to the 1.0x equity ceiling)
- Holds up to 300 simultaneous Long/Short positions across Binance, Hyperliquid & IBKR proxy
- Exercises nonlinear impact ($1.5M+ legs on BTCUSDT / hyperliquid:BTC), thin-liquidity quotes,
  sub-cent billion-unit coins (1000SATS / DOGS / NEIRO / 1MBABYDOGE), cross-zero hourly flips,
  and 100-symbol hourly implicit closes + fresh opens (~400 fills per rebalance).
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
TARGET_GROSS_RATIO = Decimal("0.985")
MAX_POSITIONS = 300
ROTATE_COUNT = 100

IMPACT_ANCHORS = ("binance:BTCUSDT", "hyperliquid:BTC")
IBKR_AND_THIN = (
    "ibkr:usequity:4815747",
    "hyperliquid:xyz:NVDA",
    "hyperliquid:para:DRV",
    "hyperliquid:para:TREAD",
)
EXTREME_MICRO_COINS = (
    "binance:1000SATSUSDT",
    "binance:DOGSUSDT",
    "binance:NEIROUSDT",
    "binance:1MBABYDOGEUSDT",
    "binance:0GUSDT",
    "hyperliquid:2Z",
)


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


def valid_rate(raw, allow_empty: bool = False) -> Decimal | None:
    if raw is None or raw == "":
        return Decimal("0") if allow_empty else None
    val = parse_dec(raw)
    if val is None or val < 0 or val >= Decimal("10000"):
        return None
    return val


def is_valid_quote(key: str, quotes: dict[str, dict], now_ms: int) -> bool:
    q = quotes.get(key)
    if not isinstance(q, dict):
        return False
    stamp = q.get("as_of_ms")
    if type(stamp) is not int or stamp <= 0 or not 0 <= now_ms - stamp <= 60_000:
        return False
    price = parse_dec(q.get("price"))
    if price is None or not (MIN_PRICE <= price < MAX_NUM):
        return False
    fee = valid_rate(q.get("fee_bps"))
    slip = valid_rate(q.get("slippage_bps"))
    impact = valid_rate(q.get("impact_bps_per_million"), allow_empty=True)
    if fee is None or slip is None or impact is None or slip < ONE:
        return False
    if not q.get("thin") and slip != ONE:
        return False
    venue = q.get("venue")
    underlying = q.get("underlying")
    if not isinstance(underlying, str) or not underlying:
        return False
    price_source = q.get("price_source", "")
    mapped = q.get("mapped_instrument", "")
    if venue in ("binance", "hyperliquid"):
        return not mapped and price_source in ("", "datahub")
    if venue == "ibkr":
        if price_source not in ("ibkr", "proxy") or not mapped:
            return False
        ref = quotes.get(mapped)
        if not ref or ref.get("venue") not in ("binance", "hyperliquid"):
            return False
        if ref.get("underlying") != underlying or not is_valid_quote(mapped, quotes, now_ms):
            return False
        if price_source == "proxy":
            ref_price = parse_dec(ref.get("price"))
            if ref_price != price or q.get("as_of_ms") != ref.get("as_of_ms"):
                return False
        return True
    return False


def quantize_qty(signed_usd: Decimal, price: Decimal) -> Decimal:
    raw_qty = (abs(signed_usd) / price).quantize(QTY_STEP, ROUND_DOWN)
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
    all_ids = set(desired_qtys.keys()) | set(old_qtys.keys())
    for inst in all_ids:
        q = book[inst]
        price = Decimal(q["price"])
        new_qty = desired_qtys.get(inst, Decimal("0"))
        old_qty = old_qtys.get(inst, Decimal("0"))
        delta = new_qty - old_qty
        if delta != 0:
            ref_notional = abs(delta) * price
            slip = Decimal(q["slippage_bps"]) * ONE_BP
            impact_bps = Decimal(q.get("impact_bps_per_million") or "0")
            impact = impact_bps * ONE_BP * ref_notional * PER_MILLION
            adj = slip + impact
            if adj >= Decimal("0.5"):
                # Protect against extreme illiquid impact blowing up fill price
                adj = Decimal("0.5")
            fill_price = price * (ONE + adj if delta > 0 else ONE - adj)
            fee = abs(delta * fill_price) * Decimal(q["fee_bps"]) * ONE_BP
            slip_cost = ref_notional * slip
            impact_cost = ref_notional * impact
            total_cost += fee + slip_cost + impact_cost
        if new_qty != 0:
            gross += abs(new_qty) * price
    return total_cost, gross


def build_weights(book: dict[str, dict], now_ms: int) -> dict[str, Decimal]:
    hour_bucket = now_ms // 3_600_000
    flip = Decimal("1") if hour_bucket % 2 == 0 else Decimal("-1")

    weights: dict[str, Decimal] = {}

    # 1. Heavy impact anchors (~30% gross across BTCUSDT + hyperliquid:BTC, delta-hedged pair)
    anchors = [k for k in IMPACT_ANCHORS if k in book]
    if len(anchors) == 2:
        weights[anchors[0]] = Decimal("0.15") * flip
        weights[anchors[1]] = Decimal("-0.15") * flip
    elif len(anchors) == 1:
        weights[anchors[0]] = Decimal("0.18") * flip

    # 2. IBKR proxy + thin-liquidity cluster (~8% gross)
    ibkr_nvda = "ibkr:usequity:4815747"
    hl_nvda = "hyperliquid:xyz:NVDA"
    if ibkr_nvda in book:
        weights[ibkr_nvda] = Decimal("0.03") * flip
    if hl_nvda in book:
        weights[hl_nvda] = Decimal("-0.03") * flip
    for idx, sym in enumerate(("hyperliquid:para:DRV", "hyperliquid:para:TREAD")):
        if sym in book:
            weights[sym] = (Decimal("0.01") if idx % 2 == 0 else Decimal("-0.01")) * flip

    # 3. Sub-cent billion-unit coins (~4% gross)
    micro = [k for k in EXTREME_MICRO_COINS if k in book and k not in weights]
    for idx, sym in enumerate(micro):
        sign = flip if idx % 2 == 0 else -flip
        weights[sym] = sign * Decimal("0.006")

    # 4. Fill remaining slots up to MAX_POSITIONS with core-flip + hourly-rotating alts
    pool = sorted(k for k in book if k not in weights and book[k].get("venue") in ("binance", "hyperliquid"))
    slots_left = max(0, MAX_POSITIONS - len(weights))
    if pool and slots_left > 0:
        if len(pool) <= slots_left:
            chosen = pool
        else:
            rotate_n = min(ROTATE_COUNT, slots_left // 3, len(pool))
            core_n = slots_left - rotate_n
            core = pool[:core_n]
            rest = pool[core_n:]
            if rest:
                offset = (hour_bucket * rotate_n) % len(rest)
                rotated = [rest[(offset + i) % len(rest)] for i in range(min(rotate_n, len(rest)))]
            else:
                rotated = []
            chosen = core + rotated

        # Allocate remaining gross weight across chosen alts (60/40 directional tilt that flips hourly)
        used = sum(abs(w) for w in weights.values())
        rem_weight = max(Decimal("0.10"), ONE - used)
        per_alt = rem_weight / Decimal(len(chosen))
        for idx, sym in enumerate(chosen):
            # 3-to-2 tilt (60% same-sign as flip, 40% opposite) -> every core coin crosses zero each hour
            sign = flip if (idx % 5) in (0, 1, 2) else -flip
            weights[sym] = sign * per_alt

    # Normalize so sum(|w|) == 1.0 exactly (handles tiny synthetic fixtures like 5 quotes cleanly)
    total_abs = sum(abs(w) for w in weights.values())
    if total_abs <= 0:
        raise ValueError("no eligible instruments")
    return {k: w / total_abs for k, w in weights.items()}


def decide(snapshot: dict) -> dict:
    if snapshot["version"] != 1:
        raise ValueError("unsupported paper version")
    account = snapshot["account"]
    now_ms = snapshot["now_ms"]
    equity = parse_dec(account["equity"])
    if equity is None or equity <= 0:
        raise ValueError("positive equity required")

    raw_quotes = snapshot["quotes"]
    quotes = {q["instrument"]: q for q in raw_quotes}
    if len(quotes) != len(raw_quotes) or not all(quotes):
        raise ValueError("duplicate or empty instrument")

    book = {key: q for key, q in quotes.items() if is_valid_quote(key, quotes, now_ms)}

    old_qtys: dict[str, Decimal] = {}
    for pos in account["positions"]:
        key = pos["instrument"]
        if key not in book:
            raise ValueError(f"missing fresh holding quote: {key}")
        q_val = parse_dec(pos["quantity"])
        if q_val is None:
            raise ValueError(f"invalid holding quantity: {key}")
        old_qtys[key] = q_val

    with localcontext() as ctx:
        ctx.prec = 80
        weights = build_weights(book, now_ms)
        budget = equity * TARGET_GROSS_RATIO
        desired_qtys: dict[str, Decimal] = {}

        # Iteratively enforce gross <= 99.0% of exact post-cost equity
        for _ in range(4):
            desired_qtys = {}
            for inst, w in weights.items():
                qty = quantize_qty(budget * w, Decimal(book[inst]["price"]))
                if qty != 0:
                    desired_qtys[inst] = qty
            cost, gross = simulate_cost_and_gross(desired_qtys, old_qtys, book)
            post_equity = equity - cost
            if post_equity <= 0:
                raise ValueError("trade costs exceed equity")
            limit = post_equity * Decimal("0.990")
            if gross <= limit:
                break
            budget = budget * (post_equity * TARGET_GROSS_RATIO) / gross

        targets = [
            {"instrument": inst, "quantity": format(qty, "f")}
            for inst, qty in sorted(desired_qtys.items())
            if qty != 0
        ]
        if not targets:
            raise ValueError("no valid targets generated")
        return {"targets": targets}


if __name__ == "__main__":
    print(json.dumps(decide(json.load(sys.stdin)), allow_nan=False))
