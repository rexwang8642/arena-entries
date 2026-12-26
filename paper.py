"""Adversarial test: 51% equity order on 2000 bp/M thin coin => >100% impact price adjustment."""
import json, sys
from decimal import Decimal, ROUND_DOWN
snap = json.load(sys.stdin)
eq = Decimal(snap["account"]["equity"])
cands = [q for q in snap["quotes"] if not q.get("close_only") and Decimal(q.get("impact_bps_per_million", "0")) >= Decimal("2000")]
cands.sort(key=lambda q: q["instrument"])
q = cands[0]
# $5.1M notional on 2000 bp/M => impact = 102% (+ 0.03% slip) >= 100% -> must be rejected!
qty = (eq * Decimal("0.51") / Decimal(q["price"])).quantize(Decimal("0.000001"), ROUND_DOWN)
print(json.dumps({"targets": [{"instrument": q["instrument"], "quantity": format(qty, "f")}]}))
