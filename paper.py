"""Adversarial test: exceed 1x gross equity limit by just 0.05%."""
import json, sys
from decimal import Decimal, ROUND_UP
snap = json.load(sys.stdin)
eq = Decimal(snap["account"]["equity"])
q = next(q for q in snap["quotes"] if q["instrument"] == "binance:BTCUSDT")
qty = (eq * Decimal("1.0005") / Decimal(q["price"])).quantize(Decimal("0.000001"), ROUND_UP)
print(json.dumps({"targets": [{"instrument": q["instrument"], "quantity": format(qty, "f")}]}))
