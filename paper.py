"""Offline paper v1 example. Enter a small basket once, then hold it."""

import json
import sys
from decimal import ROUND_DOWN, Decimal, InvalidOperation, localcontext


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


def decide(snapshot: dict) -> dict:
    if snapshot["version"] != 1:
        raise ValueError("unsupported paper version")
    account = snapshot["account"]
    equity = Decimal(account["equity"])
    if not equity.is_finite() or equity <= 0:
        raise ValueError("positive equity required")

    # The host supplies eligible listings. Recheck freshness against the snapshot clock.
    quotes = {q["instrument"]: q for q in snapshot["quotes"]}
    if len(quotes) != len(snapshot["quotes"]) or not all(quotes):
        raise ValueError("duplicate or empty instrument")
    book = {key: q for key, q in quotes.items() if fresh(q, snapshot["now_ms"])}
    direct = {
        key: q for key, q in book.items()
        if q.get("venue") in ("binance", "hyperliquid") and q.get("underlying")
        and not q.get("mapped_instrument") and q.get("price_source", "") in ("", "datahub")
    }

    # Targets replace ALL holdings. Never filter positions down to available quotes.
    held = {}
    for position in account["positions"]:
        key = position["instrument"]
        quote = book.get(key)
        if quote is None:
            raise ValueError("missing fresh holding quote")
        if any(position.get(field, "") != quote.get(field, "")
               for field in ("mapped_instrument", "price_source")):
            raise ValueError("holding source changed")
        if key not in direct:
            ref = direct.get(quote.get("mapped_instrument"))
            if (quote.get("venue") != "ibkr" or ref is None
                    or quote.get("price_source") not in ("ibkr", "proxy")
                    or ref["underlying"] != quote.get("underlying")):
                raise ValueError("missing fresh holding reference")
            if quote["price_source"] == "proxy" and (
                Decimal(quote["price"]) != Decimal(ref["price"])
                or quote["as_of_ms"] != ref["as_of_ms"]
            ):
                raise ValueError("proxy differs from reference")
        quantity = position["quantity"]
        if (key in held or not isinstance(quantity, str) or not Decimal(quantity).is_finite()
                or not Decimal(quantity)):
            raise ValueError("invalid holding")
        held[key] = quantity
    if held:
        return {"targets": [{"instrument": k, "quantity": held[k]} for k in sorted(held)]}

    # One direct listing per venue, never double up on the same underlying.
    # Keep IDs opaque and use their exact spelling as a stable tie-breaker.
    selected = []
    for key in sorted(direct):
        quote = direct[key]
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
    return {"targets": targets}


if __name__ == "__main__":
    print(json.dumps(decide(json.load(sys.stdin)), allow_nan=False))
