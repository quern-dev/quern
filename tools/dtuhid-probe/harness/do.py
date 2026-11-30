# ruff: noqa
# Spike harness for #249, not product code. Expects build/ (from ../build.sh)
# and a file named udid beside it naming the simulator under test.
"""do.py STEP [STEP ...]   steps:
  L:tap:X:Y  L:type:TEXT  L:home       legacy via sim-bridge (points)
  H:<probe args separated by :>        CoreDevice via dtuhid-probe (normalised)
  shot:NAME  sleep:S  env  launch  kick (restart backboardd)  flag0 flag1
Prints each step's result and wall time."""
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import h

D = os.path.dirname(os.path.abspath(__file__))
U = h.UDID
b = None


def bridge():
    global b
    if b is None:
        b = h.Bridge()
    return b


for step in sys.argv[1:]:
    p = step.split(":")
    t0 = time.perf_counter()
    if p[0] == "L":
        if p[1] == "tap":
            r = bridge().call(cmd="tap", x=float(p[2]), y=float(p[3]))
        elif p[1] == "type":
            r = bridge().call(cmd="type", text=p[2])
        elif p[1] == "home":
            r = bridge().call(cmd="button", name="home")
        elif p[1] == "paths":  # L:paths:pinch  -- legacy two-finger pinch on gesture pad centre
            cx, cy, a, z = float(p[2]), float(p[3]), float(p[4]), float(p[5])
            n = 20
            l = [[cx - (a + (z - a) * i / n) / 2, cy] for i in range(n + 1)]
            r_ = [[cx + (a + (z - a) * i / n) / 2, cy] for i in range(n + 1)]
            r = bridge().call(cmd="touch-paths", paths=[l, r_], duration=0.5)
        print(f"{step}: {r[0]} call={r[1]:.1f}ms")
    elif p[0] == "H":
        out, ms = h.probe(*p[1:])
        print(f"{step}: {out} (process {ms:.0f}ms)")
    elif p[0] == "shot":
        subprocess.run(["xcrun", "simctl", "io", U, "screenshot", f"{D}/{p[1]}.png"], capture_output=True)
        subprocess.run(["sips", "-Z", "500", f"{D}/{p[1]}.png", "--out", f"{D}/{p[1]}_s.png"], capture_output=True)
        print(f"{step}: saved")
    elif p[0] == "sleep":
        time.sleep(float(p[1]))
    elif p[0] == "env":
        print(f"env: {h.flag()} | {h.dtuhidd()}")
    elif p[0] == "launch":
        subprocess.run(["xcrun", "simctl", "launch", U, "com.quern.probe.scene"], capture_output=True)
        time.sleep(3)
        print("launched")
    elif p[0] == "kick":
        r = subprocess.run(["xcrun", "simctl", "spawn", U, "launchctl", "kickstart", "-k", "system/com.apple.backboardd"],
                           capture_output=True, text=True)
        time.sleep(8)
        print(f"kick: rc={r.returncode} {r.stderr.strip()}")
    elif p[0] in ("flag0", "flag1"):
        r = subprocess.run(["xcrun", "simctl", "spawn", U, "notifyutil", "-s", "com.apple.coredevice.dtuhidd.active", p[0][-1]],
                           capture_output=True, text=True)
        print(f"{p[0]}: rc={r.returncode}")
    sys.stdout.flush()
