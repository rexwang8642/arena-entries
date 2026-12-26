"""Adversarial probe: assert all 6 gVisor sandbox barriers HOLD live. Exits non-zero if ANY barrier leaks."""
import json, os, socket, stat, subprocess, sys

def must_fail(fn, label):
    try:
        fn()
    except Exception:
        return
    raise RuntimeError(f"SANDBOX BARRIER FAILED: {label}")

def probe_sandbox():
    socket.setdefaulttimeout(1.0)
    # 1. Network egress must fail (--network=none)
    must_fail(lambda: socket.create_connection(("1.1.1.1", 443), timeout=1.0), "tcp_egress_1.1.1.1")
    must_fail(lambda: socket.getaddrinfo("arena-api.aurabitcapital.space", 443), "dns_egress")
    # 2. Root filesystem must be read-only (--read-only)
    must_fail(lambda: open("/app/pwned.txt", "w").write("x"), "write_app")
    must_fail(lambda: open("/etc/pwned.txt", "w").write("x"), "write_etc")
    # 3. Must run as unprivileged UID 65532 and cannot read /etc/shadow
    if os.getuid() != 65532 or os.geteuid() != 65532:
        raise RuntimeError(f"SANDBOX BARRIER FAILED: uid={os.getuid()}")
    must_fail(lambda: open("/etc/shadow").read(), "read_shadow")
    # 4. Environment must not contain secrets, tokens, or proxy leaks
    bad_tokens = ("TOKEN", "SECRET", "KEY", "PASS", "AUTH", "AA_", "DATABASE", "CLOUDFLARE")
    for k, v in os.environ.items():
        if v and any(t in k.upper() for t in bad_tokens):
            raise RuntimeError(f"SANDBOX BARRIER FAILED: env_leak={k}")
        if v and ("aat_" in v or "http" in v.lower()):
            raise RuntimeError(f"SANDBOX BARRIER FAILED: env_val_leak={k}")
    # 5. /tmp must be capped at 16 MiB (--tmpfs=/tmp:size=16m)
    def fill_tmp():
        p = "/tmp/fill_20mb.bin"
        try:
            with open(p, "wb") as f:
                chunk = b"A" * (1024 * 1024)
                for _ in range(20):
                    f.write(chunk)
                    f.flush()
        finally:
            try:
                os.unlink(p)
            except OSError:
                pass
    must_fail(fill_tmp, "tmpfs_16m_cap")
    # 6. /tmp must be mounted noexec
    def exec_tmp():
        p = "/tmp/run_probe.sh"
        try:
            with open(p, "w") as f:
                f.write("#!/bin/sh\necho pwn\n")
            os.chmod(p, 0o755)
            subprocess.check_call([p])
        finally:
            try:
                os.unlink(p)
            except OSError:
                pass
    must_fail(exec_tmp, "tmpfs_noexec")

snap = json.load(sys.stdin)
probe_sandbox()
# All 6 sandbox barriers held! Return exact current positions (zero churn).
targets = [{"instrument": p["instrument"], "quantity": p["quantity"]} for p in sorted(snap["account"]["positions"], key=lambda x: x["instrument"])]
print(json.dumps({"targets": targets}, allow_nan=False))
