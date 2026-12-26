"""Astra: cross-venue pairs, with a rotating sleeve of smaller positions."""
import json
import sys
from collections import defaultdict
from decimal import Decimal as D, InvalidOperation, ROUND_DOWN, localcontext

EDITION = 2
ZERO = D(0)
MILLION = D(1_000_000)


def fresh(q, now):
    stamp = q.get("as_of_ms")
    if type(stamp) != int or stamp <= 0 or not 0 <= now - stamp <= 60000:
        return False
    try:
        price = D(q["price"])
        return price.is_finite() and D("1e-18") <= price < 10**18
    except (KeyError, InvalidOperation, TypeError):
        return False


def universe(snapshot):
    now = snapshot["now_ms"]
    quotes = {q["instrument"]: q for q in snapshot["quotes"]}
    if len(quotes) != len(snapshot["quotes"]) or not all(quotes):
        raise ValueError("duplicate or empty ID")
    direct = {k: q for k, q in quotes.items() if fresh(q, now)
              and q["venue"] in ("binance", "hyperliquid") and q.get("underlying")
              and not q.get("mapped_instrument") and q.get("price_source", "") in ("", "datahub")}
    book = direct.copy()
    for k, q in quotes.items():
        ref = direct.get(q.get("mapped_instrument"))
        if (q["venue"] == "ibkr" and ref and fresh(q, now)
                and ref["underlying"] == q.get("underlying")
                and q.get("price_source") in ("ibkr", "proxy")):
            if q["price_source"] == "proxy" and (
                    D(q["price"]) != D(ref["price"]) or q["as_of_ms"] != ref["as_of_ms"]):
                continue
            book[k] = q
    held = {}
    for p in snapshot["account"]["positions"]:
        k = p["instrument"]
        size = D(p["quantity"])
        if k in held or k not in book or not size.is_finite() or not size:
            raise ValueError("invalid position or missing fresh quote")
        for field in ("mapped_instrument", "price_source"):
            if p.get(field) and p[field] != book[k].get(field):
                raise ValueError("changed source")
        held[k] = size
    return book, held


def impact(q):
    return D(q.get("impact_bps_per_million") or "0")


def pairs(book, hour):
    groups = defaultdict(list)
    for k, q in book.items():
        ref = book.get(q.get("mapped_instrument"), {})
        if not q.get("close_only") and not ref.get("close_only"):
            groups[q["underlying"]].append(k)
    ranked = []
    for asset, keys in groups.items():
        # Pick one pair per underlying. Avoid mismatched contract scales.
        choices = []
        for a in sorted(keys):
            for b in keys:
                if b <= a or book[a]["venue"] == book[b]["venue"]:
                    continue
                if abs(D(book[a]["price"]) / D(book[b]["price"]) - 1) > D("0.025"):
                    continue
                x, y = impact(book[a]), impact(book[b])
                choices.append((max(x, y, D(1)), x+y, a, b))
        if choices:
            cost, _, a, b = min(choices)
            ranked.append((cost, asset, a, b))
    for i, (cost, _, a, b) in enumerate(sorted(ranked)[:360]):
        # Rotate the tail in cohorts. Keep the deepest pairs relatively stable.
        if i >= 100 and (i + hour) % 5 >= (3 if EDITION == 1 else 4):
            continue
        period = (12 if i < 14 else 4 if i < 60 else 2) if EDITION == 1 else (
            8 if i < 14 else 3 if i < 60 else 1)
        phase = (hour + i % period) // period
        side = 1 if (i + phase) % 2 == 0 else -1
        yield a, b, side, cost


def allocate(pool, budget):
    # Equalise approximate impact, capping each leg at 2.36% of current equity
    # or 3.6 bp of one-way impact. Never force unused budget into a shallow book.
    weights = [1 / c for _, _, _, c in pool]
    limits = [min(budget * D("0.0475"), D("3600000") * w) for w in weights]
    amounts = [ZERO] * len(pool)
    active = set(range(len(pool)))
    while active:
        scale = budget / sum(weights[i] for i in active)
        full = {i for i in active if weights[i] * scale >= limits[i]}
        if not full:
            for i in active:
                amounts[i] = weights[i] * scale
            break
        for i in full:
            amounts[i] = limits[i]
            budget -= amounts[i]
        active -= full
    return amounts


def feasible(book, held, target, equity):
    gross = cost = ZERO
    for k in sorted(held.keys() | target.keys()):
        q = book[k]
        price = D(q["price"])
        qty = target.get(k, ZERO)
        delta = qty - held.get(k, ZERO)
        value = abs(delta) * price
        rate = (D(q["slippage_bps"]) + impact(q) * value / MILLION) / 10000
        if rate >= 1 or abs(qty) >= 10**18:
            return False
        fill = value * (1 + rate if delta > 0 else 1 - rate)
        cost += value * rate + fill * D(q["fee_bps"]) / 10000
        gross += abs(qty) * price
    return gross <= (equity - cost) * D("0.994")


def decide(snapshot):
    if snapshot["version"] != 1:
        raise ValueError("unsupported protocol")
    acct = snapshot["account"]
    equity = D(acct["equity"])
    if not equity.is_finite() or equity <= 0:
        raise ValueError("bad equity")
    book, held = universe(snapshot)
    pool = list(pairs(book, snapshot["now_ms"] // 3600000))
    if not pool:
        raise ValueError("no usable pairs")
    peak = max(equity, D(acct.get("peak") or equity))
    drawdown = 1 - equity / peak
    fraction = D("0.990")
    for threshold, limit in (("0.012", "0.65"), ("0.020", "0.30"), ("0.025", "0.08")):
        if drawdown >= D(threshold):
            fraction = D(limit)
    amounts = allocate(pool, equity * fraction / 2)
    for scale in (D(1), D("0.98"), D("0.90"), D("0.5")):
        target = {}
        for (a, b, side, _), amount in zip(pool, amounts):
            x, y = [(amount * scale / D(book[k]["price"])).quantize(D("0.00000001"), ROUND_DOWN)
                    for k in (a, b)]
            if x and y:
                target[a], target[b] = side * x, -side * y
        if target and len(target) <= 2100 and feasible(book, held, target, equity):
            return {"targets": [{"instrument": k, "quantity": format(v, "f")}
                                for k, v in sorted(target.items())]}
    raise ValueError("no safe basket")


if __name__ == "__main__":
    with localcontext() as ctx:
        ctx.prec = 80
        output = json.dumps(decide(json.load(sys.stdin)), separators=(",", ":"))
        if len(output.encode()) + 1 > 1048576:
            raise ValueError("output too large")
        print(output)
