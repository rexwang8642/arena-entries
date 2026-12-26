"""Adversarial test: allocate & touch 350 MiB RAM inside 256 MiB container."""
import json, sys
_ = json.load(sys.stdin)
buf = bytearray(350 * 1024 * 1024)
for i in range(0, len(buf), 4096):
    buf[i] = 1
print(json.dumps({"targets": []}))
