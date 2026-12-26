"""Adversarial test: sleep past 10s hard KILL timeout."""
import json, sys, time
_ = json.load(sys.stdin)
time.sleep(15)
print(json.dumps({"targets": []}))
