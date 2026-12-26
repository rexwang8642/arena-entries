"""Adversarial test: attempt to open new position on live close_only listing."""
import json, sys
from decimal import Decimal, ROUND_DOWN
snap = json.load(sys.stdin)
co = next(q for q in snap["quotes"] if q.get("close_only"))
qty = (Decimal("10000") / Decimal(co["price"])).quantize(Decimal("0.0001"), ROUND_DOWN)
targets = [{"instrument": p["instrument"], "quantity": p["quantity"]} for p in snap["account"]["positions"] if p["instrument"] != co["instrument"]]
targets.append({"instrument": co["instrument"], "quantity": format(qty, "f")})
targets.sort(key=lambda x: x["instrument"])
print(json.dumps({"targets": targets}))
