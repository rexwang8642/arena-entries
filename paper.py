"""Offline paper v1 V2 trial: prefer mainstream BTC/SOL across venues (1% equity basket)."""

import json
import sys
from decimal import ROUND_DOWN, Decimal, InvalidOperation, localcontext

PREFERRED_UNDERLYINGS = ("u:btc", "u:sol", "u:eth", "btc", "sol", "eth")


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


def rank_key(item: tuple[str, dict]) -> tuple[int, str]:
    key, quote = item
    u = str(quote.get("underlying", "")).lower()
    if u in PREFERRED_UNDERLYINGS:
        return (PREFERRED_UNDERLYINGS.index(u), key)
    return (len(PREFERRED_UNDERLYINGS), key)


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

    # Verify all currently held positions have fresh quotes before rebalancing.
    for position in account["positions"]:
        key = position["instrument"]
        quote = book.get(key)
        if quote is None:
            raise ValueError("missing fresh holding quote")

    selected = []
    for key, quote in sorted(direct.items(), key=rank_key):
        if any(q["venue"] == quote["venue"] or q["underlying"] == quote["underlying"]
               for q in selected):
            continue
        selected.append(quote)
    if not selected:
        raise ValueError("no fresh eligible direct quote")

    targets = []
    with localcontext() as ctx:
        ctx.prec = 80
        budget = equity * Decimal("0.01") / len(selected)
        for quote in selected:
            quantity = (budget / Decimal(quote["price"])).quantize(Decimal("0.000001"), ROUND_DOWN)
            if not 0 < quantity < 10**18:
                raise ValueError("target out of range")
            targets.append({"instrument": quote["instrument"], "quantity": format(quantity, "f")})
    return {"targets": sorted(targets, key=lambda x: x["instrument"])}


if __name__ == "__main__":
    print(json.dumps(decide(json.load(sys.stdin)), allow_nan=False))
