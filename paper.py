"""Offline paper v2 hot-swap test: preserve existing holdings and add a small NVDA IBKR-proxy leg."""

import json
import sys
from decimal import ROUND_DOWN, Decimal, InvalidOperation, localcontext

NVDA_IBKR = "ibkr:usequity:4815747"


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
    held_underlyings = set()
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
        if quote.get("underlying"):
            held_underlyings.add(quote["underlying"])

    if held:
        targets_map = dict(held)
        # V2 incremental leg: keep every existing V1 position untouched and add ~0.5% NVDA (IBKR proxy) once.
        nvda = book.get(NVDA_IBKR)
        if (nvda is not None and NVDA_IBKR not in targets_map
                and nvda.get("underlying") not in held_underlyings
                and valid_ibkr(nvda, direct)):
            with localcontext() as ctx:
                ctx.prec = 80
                shares = (equity * Decimal("0.005") / Decimal(nvda["price"])).quantize(
                    Decimal("1"), ROUND_DOWN
                )
            if 0 < shares < 10**18:
                targets_map[NVDA_IBKR] = format(shares, "f")
        return {"targets": [{"instrument": k, "quantity": targets_map[k]} for k in sorted(targets_map)]}

    # Flat account fallback (used on synthetic smoke input): one direct listing per venue + NVDA proxy if fresh.
    major_order = ("u:btc", "u:eth", "u:sol", "btc", "eth", "sol")

    def selection_key(instrument: str) -> tuple[int, str]:
        underlying = str(direct[instrument].get("underlying", "")).lower()
        try:
            return (major_order.index(underlying), instrument)
        except ValueError:
            return (len(major_order), instrument)

    selected = []
    for key in sorted(direct, key=selection_key):
        quote = direct[key]
        if any(q["venue"] == quote["venue"] or q["underlying"] == quote["underlying"]
               for q in selected):
            continue
        selected.append(quote)
    selected.sort(key=lambda q: q["instrument"])
    if not selected:
        raise ValueError("no fresh eligible direct quote")
    targets_map = {}
    with localcontext() as ctx:
        ctx.prec = 80
        budget = equity * Decimal("0.01") / len(selected)
        for quote in selected:
            quantity = (budget / Decimal(quote["price"])).quantize(Decimal("0.000001"), ROUND_DOWN)
            if not 0 < quantity < 10**18:
                raise ValueError("target out of range")
            targets_map[quote["instrument"]] = format(quantity, "f")
        nvda = book.get(NVDA_IBKR)
        selected_underlyings = {q.get("underlying") for q in selected}
        if (nvda is not None and nvda.get("underlying") not in selected_underlyings
                and valid_ibkr(nvda, direct)):
            shares = (equity * Decimal("0.005") / Decimal(nvda["price"])).quantize(
                Decimal("1"), ROUND_DOWN
            )
            if 0 < shares < 10**18:
                targets_map[NVDA_IBKR] = format(shares, "f")
    return {"targets": [{"instrument": k, "quantity": targets_map[k]} for k in sorted(targets_map)]}


if __name__ == "__main__":
    print(json.dumps(decide(json.load(sys.stdin)), allow_nan=False))
