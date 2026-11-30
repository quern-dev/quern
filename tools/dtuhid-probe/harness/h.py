# ruff: noqa
# Spike harness for #249, not product code. Expects build/ (from ../build.sh)
# and a file named udid beside it naming the simulator under test.
"""Spike harness: legacy input via sim-bridge, CoreDevice input via dtuhid-probe,
verification via sim-bridge's accessibility tree. Usage: python3 -I h.py CMD..."""
import json
import os
import subprocess
import time

D = os.path.dirname(os.path.abspath(__file__))
B = os.path.join(D, "build")
UDID = open(os.path.join(D, "udid")).read().strip()


class Bridge:
    def __init__(self):
        self.p = subprocess.Popen([os.path.join(B, "sim-bridge")], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.ready = json.loads(self.p.stdout.readline())

    def call(self, **kw):
        kw.setdefault("udid", UDID)
        t0 = time.perf_counter()
        self.p.stdin.write(json.dumps(kw) + "\n"); self.p.stdin.flush()
        r = json.loads(self.p.stdout.readline())
        return r, (time.perf_counter() - t0) * 1000

    def flat(self):
        r, _ = self.call(cmd="describe-ui")
        out = []
        def walk(n):
            if isinstance(n, list):
                for x in n: walk(x)
                return
            if not isinstance(n, dict): return
            out.append(n)
            for k in ("children",):
                walk(n.get(k, []))
        walk(r.get("tree"))
        return out

    def find(self, ident=None, label=None):
        for e in self.flat():
            if ident and e.get("identifier") == ident: return e
            if label and e.get("label") == label: return e
        return None

    def labels(self, prefix):
        return [e.get("label") or e.get("value") for e in self.flat()
                if (e.get("identifier") or "").startswith(prefix)]

    def front(self):
        for e in self.flat():
            if e.get("type") == "Application" or e.get("role") == "Application":
                return e.get("label")
        f = self.flat()
        return f[0].get("label") if f else None


def probe(*cmd):
    t0 = time.perf_counter()
    r = subprocess.run([os.path.join(B, "dtuhid-probe"), UDID, *cmd], capture_output=True, text=True)
    return r.stdout.strip() + (" | " + r.stderr.strip() if r.stderr.strip() else ""), (time.perf_counter() - t0) * 1000


def flag():
    return subprocess.run(["xcrun", "simctl", "spawn", UDID, "notifyutil", "-g",
                           "com.apple.coredevice.dtuhidd.active"], capture_output=True, text=True).stdout.strip()


def dtuhidd():
    out = subprocess.run(["xcrun", "simctl", "spawn", UDID, "launchctl", "list"], capture_output=True, text=True).stdout
    return [l for l in out.splitlines() if "dtuhid" in l or "backboardd" in l]


if __name__ == "__main__":
    b = Bridge()
    print("ready", b.ready)
    print(json.dumps(b.flat()[:3], indent=1)[:1500])
