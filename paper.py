"""Offline paper v3 extreme boundary strategy:
Flip existing V2 longs directly to shorts across all 3 venues and run a ~98% gross
delta-balanced 120-instrument long/short mega-basket (40 Binance + 40 Hyperliquid + 40 IBKR proxies).
"""

import json
import sys
from decimal import ROUND_DOWN, Decimal, InvalidOperation, localcontext

FLIP_TO_SHORT = (
    "binance:BTCUSDC",
    "hyperliquid:ETH",
    "ibkr:usequity:4815747",
)


def fresh(quote: dict, now: int) -> bool:
    stamp = quote.get("as_of_ms")
    if type(stamp) is not int or stamp <= 0 or not 0 <= now - stamp <= 60_000:
        return False
    if not isinstance(quote.get("price"), str):
        return False
    try:
        price = Decimal(quote["price"])
    except InvalidOperation:
        return False
    return price.is_finite() and Decimal("1e-18") <= price < 10**18


def valid_ibkr(quote: dict, direct: dict) -> bool:
    if quote.get("venue") != "ibkr":
        return False
    source = quote.get("price_source")
    if source == "ibkr":
        return True
    if source != "proxy":
        return False
    ref = direct.get(quote.get("mapped_instrument"))
    if ref is None or ref.get("underlying") != quote.get("underlying"):
        return False
    return (
        Decimal(quote["price"]) == Decimal(ref["price"])
        and quote["as_of_ms"] == ref["as_of_ms"]
    )


def pick_venue(quotes: list[dict], venue: str, must_have: list[str], count: int) -> list[dict]:
    pool = [q for q in quotes if q.get("venue") == venue]
    by_i = {q["instrument"]: q for q in pool}
    chosen = []
    seen = set()
    for inst in must_have:
        if inst in by_i and inst not in seen:
            chosen.append(by_i[inst])
            seen.add(inst)
    rem_safe = [
        q for q in pool
        if q["instrument"] not in seen
        and Decimal(q.get("impact_bps_per_million", "1")) <= Decimal("500")
    ]
    rem_safe.sort(key=lambda q: (-Decimal(q.get("volume_24h_usd", "0")), q["instrument"]))
    thin_safe = [q for q in rem_safe if q.get("thin") or q.get("slippage_bps") == "3"]
    liq_safe = [q for q in rem_safe if q not in thin_safe]
    need_liq = max(0, (count - len(chosen)) // 2)
    for q in liq_safe[:need_liq] + thin_safe + rem_safe:
        if len(chosen) >= count:
            break
        if q["instrument"] not in seen:
            chosen.append(q)
            seen.add(q["instrument"])
    return chosen[:count]


def decide(snapshot: dict) -> dict:
    if snapshot["version"] != 1:
        raise ValueError("unsupported paper version")
    account = snapshot["account"]
    equity = Decimal(account["equity"])
    if not equity.is_finite() or equity <= 0:
        raise ValueError("positive equity required")

    quotes = {q["instrument"]: q for q in snapshot["quotes"]}
    if len(quotes) != len(snapshot["quotes"]) or not all(quotes):
        raise ValueError("duplicate or empty instrument")
    book = {key: q for key, q in quotes.items() if fresh(q, snapshot["now_ms"])}
    direct = {
        key: q for key, q in book.items()
        if q.get("venue") in ("binance", "hyperliquid") and q.get("underlying")
        and not q.get("mapped_instrument") and q.get("price_source", "") in ("", "datahub")
    }

    held = {}
    for position in account["positions"]:
        key = position["instrument"]
        quote = book.get(key)
        if quote is None:
            raise ValueError("missing fresh holding quote")
        if any(position.get(field, "") != quote.get(field, "")
               for field in ("mapped_instrument", "price_source")):
            raise ValueError("holding source changed")
        if key not in direct and not valid_ibkr(quote, direct):
            raise ValueError("missing fresh holding reference")
        quantity = position["quantity"]
        if (key in held or not isinstance(quantity, str) or not Decimal(quantity).is_finite()
                or not Decimal(quantity)):
            raise ValueError("invalid holding")
        held[key] = quantity

    # Once the 120-leg mega-basket is established, hold it steady without churn.
    if len(held) >= 100:
        return {"targets": [{"instrument": k, "quantity": held[k]} for k in sorted(held)]}

    eligible = [
        q for key, q in book.items()
        if not q.get("close_only")
        and (key in direct or valid_ibkr(q, direct))
    ]
    if not eligible:
        raise ValueError("no fresh eligible quote")

    # Small synthetic fixture fallback (e.g. input.json with 5 quotes)
    if len(eligible) < 30:
        per_usd = equity * Decimal("0.20") / Decimal(len(eligible))
        targets = []
        with localcontext() as ctx:
            ctx.prec = 80
            for idx, q in enumerate(sorted(eligible, key=lambda x: x["instrument"])):
                sign = Decimal("-1") if q["instrument"] in FLIP_TO_SHORT or idx % 2 == 1 else Decimal("1")
                step = Decimal("1") if q["venue"] == "ibkr" else Decimal("0.000001")
                qty = (per_usd / Decimal(q["price"])).quantize(step, ROUND_DOWN)
                if qty > 0:
                    targets.append({"instrument": q["instrument"], "quantity": format(sign * qty, "f")})
        return {"targets": targets}

    hl_mapped_ibkr = sorted(
        q["instrument"] for q in eligible
        if q["venue"] == "ibkr" and str(q.get("mapped_instrument", "")).startswith("hyperliquid:")
    )
    bin_40 = pick_venue(eligible, "binance", ["binance:BTCUSDC", "binance:BTCUSDT", "binance:1000SATSUSDT", "binance:DOGSUSDT", "binance:NEIROUSDT"], 40)
    hl_40 = pick_venue(eligible, "hyperliquid", ["hyperliquid:ETH", "hyperliquid:BTC", "hyperliquid:SOL", "hyperliquid:HYPE"], 40)
    ibkr_40 = pick_venue(eligible, "ibkr", ["ibkr:usequity:4815747"] + hl_mapped_ibkr[:8], 40)
    basket = bin_40 + hl_40 + ibkr_40

    # Target ~97.8% gross pre-cost (~98.0% post-cost) with 60 longs & 60 shorts,
    # explicitly forcing all 3 incumbent V2 longs (BTCUSDC, ETH, NVDA) to SHORT (atomic zero-crossing flip!).
    flip_set = set(FLIP_TO_SHORT)
    shorts = [q for q in basket if q["instrument"] in flip_set]
    others = [q for q in basket if q["instrument"] not in flip_set]
    half = len(basket) // 2
    longs = []
    for q in others:
        if len(shorts) < half and len(shorts) <= len(longs):
            shorts.append(q)
        elif len(longs) < len(basket) - half:
            longs.append(q)
        else:
            shorts.append(q)

    # Size each leg uniformly so total notional = 97.8% of pre-trade equity (~48.9% long + ~48.9% short)
    with localcontext() as ctx:
        ctx.prec = 80
        per_leg = equity * Decimal("0.978") / Decimal(len(basket))
        targets_map = {}
        for sign, group in ((Decimal("1"), longs), (Decimal("-1"), shorts)):
            for q in group:
                price = Decimal(q["price"])
                step = Decimal("1") if q["venue"] == "ibkr" else Decimal("0.000001")
                qty = (per_leg / price).quantize(step, ROUND_DOWN)
                if qty <= 0:
                    qty = step
                targets_map[q["instrument"]] = format(sign * qty, "f")

    return {"targets": [{"instrument": k, "quantity": targets_map[k]} for k in sorted(targets_map)]}


if __name__ == "__main__":
    print(json.dumps(decide(json.load(sys.stdin)), allow_nan=False))
