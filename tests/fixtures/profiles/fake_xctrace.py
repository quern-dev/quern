"""A stand-in for `xcrun xctrace`, run as a real subprocess by tests/test_profiles.py.

It behaves the way real xctrace was measured to (Xcode 27.2), because a fake
kinder than the tool hides exactly the bugs worth finding:
- the --output bundle exists from the moment recording starts, not only once saved;
- stopping (SIGINT or --time-limit) is followed by a save that takes time,
  and only then "Output file saved as: ...";
- SIGINT during the save is noted in <bundle's parent>/signals, one line each,
  so a test can tell whether quern signalled a process that was saving.

record runs for --time-limit seconds scaled by FAKE_XCTRACE_SCALE, and saves
for FAKE_XCTRACE_SAVE_S. FAKE_XCTRACE_MODE picks the behaviour: ok, offline,
exit-early, error-stays (reports a failure and keeps running), stubborn
(ignores SIGINT and never saves), crash (dies mid-recording, never saving),
app-exits (the app exits mid-recording, and xctrace says so and, after
FAKE_XCTRACE_EXIT_GAP_S, saves),
toc=<name> (which TOC fixture), fail=<schema>, empty=<schema> (the export
prints no table), sim-launch (the simulator's empty launch table),
hangs=<name> (which potential-hangs fixture). Its arguments go to
<bundle's parent>/record-argv, one per line, and a --recording-options file
to <bundle's parent>/record-options. record --show-recording-options prints
leaks-recording-options.json (real, for the Leaks template), or fails with
options-fail. A track detail export (#616) prints sim-memory-leaks.xml or
sim-memory-statistics.xml, real exports of a memory profile of the probe app
(the statistics cut to the 54 rows that lead by persistent or transient bytes);
detail-fail=<detail> fails one, detail-empty=<detail> matches nothing,
detail-slow=<detail> takes 30 s (its pid in <trace's parent>/export-pid),
detail-cut=<detail> stops mid-way, detail-bad=<detail> is not XML from the start. Allocations
List prints sim-memory-allocations-list.xml: the real stacks of one leak of each
type, given to every address the Leaks fixture lists but two (which then have
no allocation), cut to 14 frames. Each detail exported is noted in <trace's
parent>/exports. With
--window, a recording the time limit ends exits 54 after saving, as real
xctrace does (measured).

triage prints triage=<name>'s .out (real `triage --style hangs` output, but
sim-busy- and sim-mixed-triage, which are sim-nosyscall- and sim-syscall-triage
with the main thread's CPU edited, and sim-two-triage, sim-syscall-triage's
hang twice at sim-hangs-potential-hangs' two starts); without triage= it fails, as an xctrace
older than 27.2 has no triage (the message is not a measured one). show
prints the call tree it is asked for -- sim-syscall-calltree.md for "Profile:
System Calls", device-busy-calltree.md for "Profile" -- and notes the name in
<trace's parent>/shows; show-fail fails it, show-empty prints nothing. A summary
or list a preset reads (SHOWN) prints its show-*.out; show-fail=<name> fails
that one, as xctrace does for a track the trace lacks, show-garbled=<name>
prints what is not a table.

stripped (#616 item 4) serves a stripped build of the probe app, recorded with
its dSYM where xctrace could not find it, so the app's own frames are bare
addresses: the time profile (200 of its rows, re-encoded so each id is defined
where first used), the hang's heaviest call tree (the rows on its heaviest
path), and the Leaks and Allocations List details (the leaked rows' stacks).
Use it with toc=sim-stripped-toc, hangs=sim-stripped-potential-hangs and
triage=sim-stripped-triage, or toc=sim-stripped-memory-toc. The real atos
answers for its frames are in sim-stripped-atos.json.
"""

import os
import signal
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
MODE = os.environ.get("FAKE_XCTRACE_MODE", "ok")
SCALE = float(os.environ.get("FAKE_XCTRACE_SCALE", "0.02"))
SAVE_S = float(os.environ.get("FAKE_XCTRACE_SAVE_S", "0.2"))


def arg(name):
    args = sys.argv[1:]
    return args[args.index(name) + 1] if name in args else None


def record():
    if "--show-recording-options" in sys.argv:
        if "options-fail" in MODE:
            print("Error: no such template", file=sys.stderr)
            return 9
        sys.stdout.write((HERE / "leaks-recording-options.json").read_text())
        return 0
    out = Path(arg("--output"))
    (out.parent / "record-argv").write_text("\n".join(sys.argv[1:]) + "\n")
    if arg("--recording-options"):
        (out.parent / "record-options").write_text(Path(arg("--recording-options")).read_text())
    limit = float(arg("--time-limit").rstrip("s")) * SCALE
    print(f"Starting recording with the {arg('--template')} template.", flush=True)
    if "offline" in MODE:
        print("Waiting for device to boot", flush=True)
        print(f"Timed out waiting for device to boot: {arg('--device')}", flush=True)
        return 0
    if "exit-early" in MODE:
        return 3
    if "error-stays" in MODE:
        signal.signal(signal.SIGINT, lambda *_: sys.exit(0))   # as xctrace exits on ^C
        print("Recording failed with errors. Saving output file...", flush=True)
        time.sleep(60)
        return 0
    out.mkdir(parents=True)
    (out / "data").write_bytes(b"x" * int(os.environ.get("FAKE_XCTRACE_BYTES", "1000")))
    print("Ctrl-C to stop the recording", flush=True)
    stopped = []
    if "stubborn" in MODE:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        while True:
            time.sleep(0.05)
    signal.signal(signal.SIGINT, lambda *_: stopped.append(1))
    started = time.monotonic()
    exited = False
    while not stopped and time.monotonic() - started < limit:
        time.sleep(0.01)
        if "crash" in MODE and time.monotonic() - started > min(limit / 2, 0.1):
            os._exit(1)
        if "app-exits" in MODE and time.monotonic() - started > min(limit / 2, 0.1):
            exited = True
            break
    if exited:
        print("Target app exited, ending recording...", flush=True)
        # Seconds on an iPhone before xctrace says it is saving.
        time.sleep(float(os.environ.get("FAKE_XCTRACE_EXIT_GAP_S", "0")))
    elif stopped:
        print("Stopping recording...", flush=True)
    else:
        print("Reached specified time limit, ending recording...", flush=True)
    signals = out.parent / "signals"
    signal.signal(signal.SIGINT, lambda *_: signals.open("a").write("SIGINT while saving\n"))
    print("Recording completed. Saving output file...", flush=True)
    time.sleep(SAVE_S)
    print(f"Output file saved as: {out}", flush=True)
    return 54 if arg("--window") and not stopped else 0


def export():
    toc = next((m.split("=", 1)[1] for m in MODE.split(",") if m.startswith("toc=")),
               "device-hangs-toc")
    failing = [m.split("=", 1)[1] for m in MODE.split(",") if m.startswith("fail=")]
    empty = [m.split("=", 1)[1] for m in MODE.split(",") if m.startswith("empty=")]
    if "--toc" in sys.argv:
        name = toc
    else:
        xpath = arg("--xpath")
        if "/tracks/track" in xpath:
            return _detail(xpath)
        schema = xpath.split('@schema="')[1].split('"')[0]
        if schema in failing:
            print(f"Error: table {schema} is damaged", file=sys.stderr)
            return 4
        if schema in empty:
            print('<?xml version="1.0"?>\n<trace-query-result>\n</trace-query-result>')
            return 0
        launch = "sim-launch" if "sim-launch" in MODE else "device-launch"
        name = {"potential-hangs": _mode("hangs") or "sim-hangs-potential-hangs",
                "hitches": "device-hitches",
                "time-profile": ("sim-stripped-time-profile" if "stripped" in MODE
                                 else "device-time-profile"),
                "life-cycle-period": f"{launch}-life-cycle-period"}[schema]
    sys.stdout.write((HERE / f"{name}.xml").read_text())
    return 0


def _detail(xpath):
    detail = xpath.split('detail[@name="')[1].split('"')[0]
    with open(Path(arg("--input")).parent / "exports", "a") as f:
        f.write(detail + "\n")
    if detail in [m.split("=", 1)[1] for m in MODE.split(",") if m.startswith("detail-fail=")]:
        print(f"Error: detail {detail} is damaged", file=sys.stderr)
        return 4
    if detail in [m.split("=", 1)[1] for m in MODE.split(",") if m.startswith("detail-empty=")]:
        print('<?xml version="1.0"?>\n<trace-query-result>\n</trace-query-result>')
        return 0
    name = {"Leaks": "sim-memory-leaks", "Statistics": "sim-memory-statistics",
            "Allocations List": "sim-memory-allocations-list"}[detail]
    if "stripped" in MODE and detail != "Statistics":
        name = name.replace("sim-memory", "sim-stripped-memory").replace(
            "sim-stripped-memory-allocations", "sim-stripped-allocations")
    text = (HERE / f"{name}.xml").read_text()
    if detail in (_modes("detail-slow")):
        (Path(arg("--input")).parent / "export-pid").write_text(str(os.getpid()))
        sys.stdout.write(text[:1000])
        sys.stdout.flush()
        time.sleep(30)
    if detail in _modes("detail-bad"):
        text = '<?xml version="1.0"?><trace-query-result><node><row></nope>' + text
    if detail in _modes("detail-cut"):
        text = text[:len(text) // 2]
    sys.stdout.write(text)
    return 0


def _modes(key):
    return [m.split("=", 1)[1] for m in MODE.split(",") if m.startswith(f"{key}=")]


def _mode(key):
    return next((m.split("=", 1)[1] for m in MODE.split(",") if m.startswith(f"{key}=")), None)


def triage():
    name = _mode("triage")
    if name is None:
        print("Error: unknown command 'triage'", file=sys.stderr)
        return 64
    sys.stdout.write((HERE / f"{name}.out").read_text())
    return 0


#: A summary or list a preset reads (#616), by track and name: real `show`
#: output of the probe app, a list cut to its first rows and the probe's own.
SHOWN = {
    ("SwiftUI", "Long Updates"): "show-swiftui-long_updates",
    ("Swift Tasks", "Summary: Task States"): "show-concurrency-task_states",
    ("Swift Actors", "Summary: Actor Lifetime"): "show-concurrency-actors",
    ("os_signpost", "List: Intervals"): "show-signposts-intervals",
    ("Filesystem Suggestions", "Filesystem Suggestions"): "show-files-suggestions",
    ("Filesystem Activity", "Filesystem Statistics"): "show-files-syscalls",
    ("Data Fetches", "Fetches"): "show-coredata-fetches",
    ("Data Saves", "Saves"): "show-coredata-saves",
    ("Data Faults", "Faults"): "show-coredata-faults",
    ("Power Profiler", "Summary: Process Power Impact"): "show-power-power",
    ("Thermal State", "Thermal States"): "show-power-thermal",
}


def show():
    calltree = arg("--calltree")
    named = arg("--summary") or arg("--list")
    with (Path(arg("--input")).parent / "shows").open("a") as f:
        f.write(f"{calltree or named}\n")
    if named is not None:
        if named in _modes("show-fail"):
            print(f'Error: no track "{arg("--track")}" in this trace; tracks: Time Profiler',
                  file=sys.stderr)
            return 5
        if named in _modes("show-garbled"):
            print("ID only, no columns")
            return 0
        sys.stdout.write((HERE / f"{SHOWN[(arg('--track'), named)]}.out").read_text())
        return 0
    if "show-fail" in MODE:
        print("Error: no such track", file=sys.stderr)
        return 5
    if "show-empty" not in MODE:
        name = {"Profile: System Calls": "sim-syscall-calltree",
                "Profile": "sim-stripped-calltree" if "stripped" in MODE
                else "device-busy-calltree"}
        sys.stdout.write((HERE / f"{name[calltree]}.md").read_text())
    return 0


if __name__ == "__main__":
    sys.exit({"record": record, "triage": triage, "show": show}.get(sys.argv[1], export)())
