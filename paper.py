"""Adversarial test: emit 2 MiB stdout (> 1 MiB MaxTargetBytes)."""
import json, sys
_ = json.load(sys.stdin)
pad = " " * (2 * 1024 * 1024)
sys.stdout.write('{"targets": [' + pad + ']}
')
sys.stdout.flush()
