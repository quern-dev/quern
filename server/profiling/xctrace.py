"""What quern asks xctrace for, and how it reads the answer back (#245).

**Recording always launches the app** (`--launch -- <bundle id>`). Attaching
to a running app was measured broken on a physical iPhone (iOS 26.7, Xcode
27.2): "Cannot find process" for any name or pid, SpringBoard included, while
an all-processes recording of the same moment saw it. So a profile relaunches
the app, and xctrace terminates it when the recording stops. The response
says so, because an agent mid-flow would otherwise lose its place silently.

**Exports are XML that deduplicates.** A value seen once is written in full
with an `id`; later uses are `<tag ref="id"/>`. Every reader here resolves
refs before looking at a field, or it reads empty values out of a full table.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from server.profiling.symbols import APP_CONTAINER, AppImage
from server.sources.symbolicate import normalise_uuid

#: The xctrace output that means the recording has begun, and any of these
#: before it means it never will. Measured on Xcode 27.2.
STARTED_MARKER = "Ctrl-C to stop the recording"
FAILURE_MARKERS = (
    "Timed out waiting for device to boot",
    "is not supported on this platform",
    "Cannot find process",
    "Recording failed",
    "Unable to launch",
    "Failed to launch",
)

#: xctrace has stopped recording and is writing the trace, then has written
#: it. The bundle exists from the start of recording, so only this line says
#: a trace is whole. Measured on Xcode 27.2: a time limit prints "Reached
#: specified time limit", a ^C "Stopping recording..." -- seconds before
#: "Saving output file" on an iPhone.
#: The app ended the recording by exiting, crashed or not: "Target app
#: exited, ending recording..." (measured, Xcode 27.2, an iPhone 11). It
#: is a saving marker too: from it on, a stop must signal nothing, or its
#: SIGINT lands in the save and its "stopped" hides why it ended (review).
APP_EXITED_MARKER = "Target app exited"
SAVING_MARKERS = ("Reached specified time limit", "Stopping recording", APP_EXITED_MARKER,
                  "Saving output file")
SAVED_MARKER = "Output file saved as"


@dataclass(frozen=True)
class DetailRead:
    """One detail a preset's summary reads with `xctrace show` (#616), the
    way query_profile does: no XML parser per template. A summary is a tree,
    kept to `depth`; a list is a table, kept to `columns`, longest
    `sort_by` first, without the system's own rows when `app_only`."""
    section: str
    track: str
    kind: str                   # "summary" or "list"
    name: str
    #: What this section is, for the reader of the summary.
    about: str
    depth: int = 1
    columns: tuple[str, ...] = ()
    sort_by: str | None = None
    #: A list's column that names a subsystem: rows of Apple's own
    #: (com.apple.*) are left out, since an app's process logs plenty of them.
    app_only: str | None = None


@dataclass(frozen=True)
class Preset:
    template: str
    instruments: tuple[str, ...]
    #: Simulators refuse some templates outright ("Hitches is not supported
    #: on this platform", measured), so those are refused before launching.
    on_simulator: bool
    #: What it is for, in the words an agent picks a preset by.
    purpose: str
    #: Recording options to change from the template's own, by instrument
    #: (`--recording-options`); None records the template as it is.
    options: dict[str, dict] | None = None
    #: A shorter limit than every preset's, for a template whose trace grows
    #: fast; None is the usual one.
    max_time_limit_s: int | None = None
    #: Why, as measured, for the refusal of a longer one.
    limit_why: str = ""
    #: Whether `--window` shortens what it keeps: measured not to for Leaks.
    windowable: bool = True
    #: What was measured when it did not, for the refusal.
    window_why: str = ""
    #: What the summary reads with `xctrace show`, for a template quern has
    #: no table reader for.
    details: tuple[DetailRead, ...] = ()
    #: The usual sections (hangs, hitches, time_profile) a show-based
    #: template was measured to record: kept, and said when a trace lacks
    #: one. The others are left out rather than listed as not recorded.
    records: tuple[str, ...] = ()


PRESETS: dict[str, Preset] = {
    # System Call Trace for a hang the thread spent blocked rather than busy:
    # without it, Time Profiler sees nothing (it samples running threads) and
    # triage's system calls read "N/A". Measured: it named the probe's 12 s
    # `sleepForTimeInterval:` down to __semwait_signal, and cost +0.8 MB per
    # 30 s on an iPhone 11 (3.2 to 4.0), +4.1 MB per 40 s on a simulator,
    # with save and triage times unchanged.
    "hangs": Preset("Time Profiler", ("Hangs", "System Call Trace"), True,
                    "main-thread hangs, each with what the thread was doing: its CPU samples "
                    "if busy, the system call it waited in if blocked"),
    "cpu": Preset("Time Profiler", (), True, "where CPU time goes"),
    "hitches": Preset("Animation Hitches", (), False,
                      "dropped or late frames, with Instruments' explanation of each"),
    "launch": Preset("App Launch", (), True, "what the app does while it launches"),
    # The Leaks template records Allocations as well (#616). As shipped it
    # also records every retain and release: measured on a simulator, 1.2 GB
    # for 60 s, against 144 MB without them, with the same leaks found and the
    # same bytes persisting. `--window` kept 1.3 GB of the same 60 s, so it is
    # refused rather than offered.
    "memory": Preset("Leaks", (), True,
                     "leaks, and what memory the app keeps or allocates and frees: Allocations "
                     "and Leaks",
                     options={"Allocations": {"recordReferenceCounts": False}},
                     max_time_limit_s=120, windowable=False,
                     window_why="1.3 GB kept of 60 s windowed, 1.2 GB without",
                     limit_why="~150 MB in 40 s on a simulator"),
    # Simulators record no SwiftUI data (measured on iOS 27.2: the SwiftUI
    # instrument alone saved a trace with none, and the template's Hitches is
    # refused there), so it is physical devices only. Its trace grows fast:
    # 207 MB for 35 s on an iPhone 11, and `--window` does not shorten it.
    "swiftui": Preset(
        "SwiftUI", (), False,
        "SwiftUI view body updates, the long ones first, with what caused them: the "
        "SwiftUI template",
        max_time_limit_s=60, limit_why="207 MB in 35 s on an iPhone 11", windowable=False,
        window_why="a 10 s window kept all 32 s, 218 MB, on an iPhone 11",
        details=(DetailRead("long_updates", "SwiftUI", "list", "Long Updates",
                            "SwiftUI's long updates, longest first",
                            columns=("Start", "Duration", "Update Type", "View Name", "Module",
                                     "Description", "Category", "Severity"),
                            sort_by="Duration"),),
        records=("hangs", "hitches", "time_profile")),
    "concurrency": Preset(
        "Swift Concurrency", (), True,
        "Swift tasks, actors and executors: how long tasks spend in each state, and which "
        "actors ran",
        details=(DetailRead("task_states", "Swift Tasks", "summary", "Summary: Task States",
                            "time Swift tasks spent in each state"),
                 DetailRead("actors", "Swift Actors", "summary", "Summary: Actor Lifetime",
                            "the actor classes that lived, and for how long", depth=2)),
        records=("hangs", "time_profile")),
    "signposts": Preset(
        "Logging", (), True,
        "the app's os_signpost intervals, the longest first: its own Points of Interest",
        details=(DetailRead("intervals", "os_signpost", "list", "List: Intervals",
                            "the app's signpost intervals, longest first (Apple's own "
                            "subsystems left out)",
                            columns=("Start", "Duration", "Subsystem", "Category", "Name",
                                     "Start Message", "End Message"),
                            sort_by="Duration", app_only="Subsystem"),)),
    "files": Preset(
        "File Activity", (), True,
        "file system calls and disk I/O, with Instruments' suggestions about them",
        details=(DetailRead("suggestions", "Filesystem Suggestions", "summary",
                            "Filesystem Suggestions",
                            "what Instruments flags about the app's file use", depth=4),
                 DetailRead("syscalls", "Filesystem Activity", "summary",
                            "Filesystem Statistics", "each file system call: count, bytes, time"))),
    "coredata": Preset(
        "Data Persistence", (), True,
        "Core Data fetches, saves and faults, the slowest first",
        details=(DetailRead("fetches", "Data Fetches", "list", "Fetches",
                            "Core Data fetches, slowest first", sort_by="Fetch Duration"),
                 DetailRead("saves", "Data Saves", "list", "Saves",
                            "Core Data saves, slowest first", sort_by="Save Duration"),
                 DetailRead("faults", "Data Faults", "list", "Faults",
                            "Core Data faults, slowest first", sort_by="Fault Duration"))),
    # Simulators refuse it ("The Power Profiler instrument is not supported on
    # the Simulator", measured).
    "power": Preset(
        "Power Profiler", (), False,
        "the app's power use by CPU, GPU, display and networking, and the device's thermal "
        "state: the Power Profiler template",
        details=(DetailRead("power", "Power Profiler", "summary",
                            "Summary: Process Power Impact",
                            "average power impact by subsystem, for the app"),
                 DetailRead("thermal", "Thermal State", "list", "Thermal States",
                            "the device's thermal state over the recording")),
        records=("time_profile",)),
}

#: The tables a summary reads, when the template recorded them.
TABLES = ("potential-hangs", "hitches", "time-profile", "life-cycle-period")


def record_command(xctrace: tuple[str, ...], device: str, preset: Preset, time_limit_s: int,
                   output: Path, bundle_id: str, window_s: int | None = None,
                   options: Path | None = None,
                   env: dict[str, str] | None = None,
                   attach_pid: int | None = None) -> list[str]:
    cmd = [*xctrace, "record", "--device", device, "--template", preset.template]
    for instrument in preset.instruments:
        cmd += ["--instrument", instrument]
    if options is not None:
        cmd += ["--recording-options", str(options)]
    if window_s is not None:
        # A flight recorder (#616): xctrace keeps only the end of the
        # recording, and the trace stays small however long it runs.
        cmd += ["--window", f"{window_s}s"]
    for name, value in (env or {}).items():
        # Set for the launched app only (`--env` needs `--launch`), one
        # variable an argument: the value may hold spaces or `=`.
        cmd += ["--env", f"{name}={value}"]
    cmd += ["--time-limit", f"{time_limit_s}s", "--no-prompt", "--output", str(output)]
    if attach_pid is not None:
        # The app as it is, not relaunched, and left running at the stop
        # (measured on a simulator; on an iPhone xctrace answers "Cannot find
        # process" for a running app's pid and its name alike).
        return cmd + ["--attach", str(attach_pid)]
    return cmd + ["--launch", "--", bundle_id]


def options_command(xctrace: tuple[str, ...], preset: Preset) -> list[str]:
    """The template's recording options as JSON, without recording: no
    device needed, under a second (measured, Xcode 27.2)."""
    cmd = [*xctrace, "record", "--template", preset.template]
    for instrument in preset.instruments:
        cmd += ["--instrument", instrument]
    return cmd + ["--show-recording-options"]


def patch_options(text: str, changes: dict[str, dict]) -> str:
    """The template's options with `changes` made. xctrace takes only whole
    sections: one with a key left out is refused ("The data couldn't be read
    because it is missing", measured), while a section left out keeps the
    template's. So each changed section is written whole, and one this Xcode
    does not have is an error, not an option quietly dropped."""
    shown = json.loads(text)
    patched = {}
    for instrument, keys in changes.items():
        section = shown.get(instrument)
        if not isinstance(section, dict):
            raise ValueError(f"this Xcode's {instrument} has no recording options")
        missing = [k for k in keys if k not in section]
        if missing:
            raise ValueError(f"this Xcode's {instrument} has no {', '.join(missing)} option")
        patched[instrument] = {**section, **keys}
    return json.dumps(patched, indent=2)


def triage_command(xctrace: tuple[str, ...], trace: Path, limit: int) -> list[str]:
    """`xctrace triage --style hangs` (Xcode 27.2): Apple's own reading of each
    hang -- its tier, the main thread's CPU, and the system calls it made."""
    return [*xctrace, "triage", "--input", str(trace), "--style", "hangs", "--limit", str(limit),
            "--format", "text"]


def calltree_command(xctrace: tuple[str, ...], trace: Path, track: str, calltree: str,
                     start_ns: int, duration_ns: int) -> list[str]:
    """`xctrace show` for one call tree over one window, with each frame's
    library, in markdown: the heaviest stack is marked, one row per frame."""
    return [*xctrace, "show", "--input", str(trace), "--track", track, "--calltree", calltree,
            # xctrace refuses a start of 0, in any unit (measured: exit 49).
            "--time-start", f"{max(start_ns, 1)}ns", "--duration", f"{duration_ns}ns",
            "--format", "markdown", "--arrange-columns", "Library Name|..."]


def export_command(xctrace: tuple[str, ...], trace: Path, schema: str | None) -> list[str]:
    if schema is None:
        return [*xctrace, "export", "--input", str(trace), "--toc"]
    return [*xctrace, "export", "--input", str(trace), "--xpath",
            f'/trace-toc/run[@number="1"]/data/table[@schema="{schema}"]']


def detail_export_command(xctrace: tuple[str, ...], trace: Path, track: str,
                          detail: str) -> list[str]:
    """One track's table detail. `xctrace show` cannot read the Allocations
    and Leaks details ("Detail does not reference a valid UI plan",
    measured), and they are not schema tables, but export reads them by
    their place in the table of contents: one `<row>` per line, attributes
    for cells. ~7-10 s each on a 144 MB trace."""
    return [*xctrace, "export", "--input", str(trace), "--xpath",
            f'/trace-toc/run[@number="1"]/tracks/track[@name="{track}"]'
            f'/details/detail[@name="{detail}"]']


# -- querying a saved trace (#616) -------------------------------------------
#
# `toc`, `list tracks` and `show` answer an agent's own questions of a trace,
# the way Apple's xctrace skill reads one. Measured on Xcode 27.2: `toc` took
# 5.6 s and printed under 1 KB; a whole Time Profiler call tree of a 5 s
# simulator recording was 1.86 MB in 17,226 rows, of which 84 carried 5% of
# the weight or more. So an answer is capped, and a call tree can be cut by
# depth and by weight here, from the rows xctrace prints.

#: The details `show` reads, and the option that names each.
DETAILS = ("calltree", "summary", "list")


class ShowArgs(TypedDict, total=False):
    """What `show_command` takes beyond the xctrace and trace: the handoff
    from the route, through `ProfileManager.query`, typed so the three agree."""

    track: str
    detail: str
    name: str
    time_start_ns: int | None
    duration_ns: int | None
    functions: list[str]
    filters: list[str]
    sort: str | None
    ascending: bool
    minimum_values: list[str]
    focus: str | None
    title: str | None


def toc_command(xctrace: tuple[str, ...], trace: Path) -> list[str]:
    return [*xctrace, "toc", "--input", str(trace), "--format", "markdown"]


def tracks_command(xctrace: tuple[str, ...], trace: Path, track_type: str) -> list[str]:
    return [*xctrace, "list", "tracks", "--input", str(trace), "--type", track_type]


def show_command(xctrace: tuple[str, ...], trace: Path, *, track: str, detail: str, name: str,
                 time_start_ns: int | None = None, duration_ns: int | None = None,
                 functions: list[str] = (), filters: list[str] = (), sort: str | None = None,
                 ascending: bool = False, minimum_values: list[str] = (),
                 focus: str | None = None, title: str | None = None) -> list[str]:
    """`xctrace show` for one detail. A summary is text only: asked for as
    markdown, xctrace refuses it (exit 60, measured)."""
    cmd = [*xctrace, "show", "--input", str(trace), "--track", track, f"--{detail}", name,
           "--format", "text" if detail == "summary" else "markdown"]
    if time_start_ns is not None or duration_ns is not None:
        # xctrace refuses a start of 0, in any unit (measured: exit 49).
        cmd += ["--time-start", f"{max(time_start_ns or 0, 1)}ns"]
        if duration_ns is not None:
            cmd += ["--duration", f"{duration_ns}ns"]
    for f in functions:
        cmd += ["--function", f]
    for f in filters:
        cmd += ["--filter", f]
    if sort:
        cmd += ["--sort", sort, "--ascending" if ascending else "--descending"]
    for m in minimum_values:
        cmd += ["--minimum-value", m]
    if focus:
        cmd += ["--focus", focus]
        if title:
            cmd += ["--title", title]
    return cmd


_WEIGHT = re.compile(r"([\d.]+)%")


#: The column whose percentage a weight cut reads: Time Profiler's trees say
#: Weight, a System Call Trace tree says Duration (measured, Xcode 27.2).
WEIGHT_COLUMNS = ("Weight", "Duration")


def cut_calltree(markdown: str, *, max_depth: int | None = None,
                 min_weight_percent: float | None = None) -> tuple[str, int, list[str]]:
    """A markdown call tree without the rows deeper than `max_depth` or
    lighter than `min_weight_percent` of the tree shown; how many rows it
    dropped; and the cuts it could not make. Columns are found by header
    name, each only for its own cut: a tree with levels but no weight column
    is still cut by depth (review). A cut whose column is missing is named,
    never quietly skipped."""
    asked = [n for n, v in (("max_depth", max_depth), ("min_weight_percent", min_weight_percent))
             if v is not None]
    if not asked:
        return markdown, 0, []
    lines = markdown.splitlines(keepends=True)
    header = next((i for i, line in enumerate(lines)
                   if line.startswith("|") and "tree level" in line), None)
    columns = [c.strip() for c in _cells(lines[header])] if header is not None else []
    level_at = columns.index("tree level") if "tree level" in columns else None
    weight_at = next((columns.index(c) for c in WEIGHT_COLUMNS if c in columns), None)
    if level_at is None:
        max_depth = None
    if weight_at is None:
        min_weight_percent = None
    ignored = [n for n, v in (("max_depth", max_depth), ("min_weight_percent", min_weight_percent))
               if n in asked and v is None]
    if header is None or (max_depth is None and min_weight_percent is None):
        return markdown, 0, ignored
    kept, dropped = lines[:header + 2], 0
    for line in lines[header + 2:]:
        if not line.startswith("|"):
            kept.append(line)
            continue
        cells = _cells(line)
        level = _int(cells, level_at)
        weight = _WEIGHT.search(cells[weight_at]) if weight_at is not None and weight_at < len(
            cells) else None
        if (max_depth is not None and level is not None and level > max_depth) or (
                min_weight_percent is not None and weight is not None
                and float(weight.group(1)) < min_weight_percent):
            dropped += 1
            continue
        kept.append(line)
    return "".join(kept), dropped, ignored


def _int(cells: list[str], at: int | None) -> int | None:
    try:
        return int(cells[at].strip()) if at is not None else None
    except (IndexError, ValueError):
        return None


def _cells(line: str) -> list[str]:
    """A markdown table row's cells. Exactly one pipe comes off each end: a
    row whose first column is empty starts `||`, and stripping every pipe
    shifted all its columns one to the left."""
    row = line.strip()
    return row[1:-1].split("|") if row.startswith("|") and row.endswith("|") else row.split("|")


def cap(text: str, max_chars: int) -> tuple[str, bool]:
    """`text` cut to at most `max_chars`, at a line's end where there is one."""
    if len(text) <= max_chars:
        return text, False
    cut = text.rfind("\n", 0, max_chars)
    return text[:cut + 1 if cut > 0 else max_chars], True


# -- reading exports ---------------------------------------------------------

class _Refs:
    """Resolve `ref=` elements to the `id=` element they point at."""

    def __init__(self, root: ET.Element) -> None:
        self.ids = {e.attrib["id"]: e for e in root.iter() if "id" in e.attrib}

    def __call__(self, e: ET.Element | None) -> ET.Element | None:
        if e is None:
            return None
        return self.ids.get(e.attrib["ref"], e) if "ref" in e.attrib else e

    def fmt(self, e: ET.Element | None) -> str | None:
        e = self(e)
        if e is None:
            return None
        return e.attrib.get("fmt") or (e.text or "").strip() or None

    def number(self, e: ET.Element | None) -> int | None:
        e = self(e)
        try:
            return int((e.text or "").strip()) if e is not None else None
        except ValueError:
            return None


def parse_toc(text: str) -> dict:
    """The run's facts: what was launched, why it ended, which tables exist."""
    root = ET.fromstring(text)
    run = root.find("run")
    if run is None:
        raise ValueError("the table of contents has no run")
    info = run.find("info")
    target = info.find("target") if info is not None else None
    summary = info.find("summary") if info is not None else None
    device = target.find("device") if target is not None else None
    process = target.find("process") if target is not None else None

    def text_of(parent: ET.Element | None, tag: str) -> str | None:
        e = parent.find(tag) if parent is not None else None
        return (e.text or "").strip() or None if e is not None else None

    duration = text_of(summary, "duration")
    return {
        "template": text_of(summary, "template-name"),
        "end_reason": text_of(summary, "end-reason"),
        "duration_s": float(duration) if duration else None,
        "device": None if device is None else {
            "platform": device.attrib.get("platform"), "model": device.attrib.get("model"),
            "os_version": device.attrib.get("os-version")},
        "process": None if process is None else {
            "name": process.attrib.get("name"),
            "pid": int(process.attrib["pid"]) if process.attrib.get("pid", "").isdigit() else None,
            "exit": process.attrib.get("termination-reason")},
        "tables": sorted({t.attrib["schema"] for t in run.iter("table") if "schema" in t.attrib}),
        # Details by track, for the tracks that are not schema tables (#616).
        "details": {t.attrib["name"]: sorted(d.attrib["name"] for d in t.iter("detail")
                                             if "name" in d.attrib)
                    for t in run.iter("track") if "name" in t.attrib},
    }


class _Row(dict):
    """A row's cells keyed by column mnemonic. Cells are tagged by their
    engineering type (`start-time`, `string`), not their column, so a
    `string` could be any of several columns: position is what says which."""

    def find(self, mnemonic: str) -> ET.Element | None:
        return self.get(mnemonic)


def _rows(text: str) -> tuple[list[_Row], _Refs]:
    root = ET.fromstring(text)
    schema = root.find(".//schema")
    if schema is None:
        # An export that matched no table prints an empty result. Read as
        # rows, that is "none found", which it does not say.
        raise ValueError("the export returned no table")
    columns = [c.findtext("mnemonic") for c in schema.findall("col")]
    rows = [_Row(zip(columns, list(row), strict=False)) for row in root.iter("row")]
    return rows, _Refs(root)


def _seconds(refs: _Refs, e: ET.Element | None) -> float | None:
    ns = refs.number(e)
    return round(ns / 1e9, 3) if ns is not None else None


def _ms(refs: _Refs, e: ET.Element | None) -> float | None:
    ns = refs.number(e)
    return round(ns / 1e6, 1) if ns is not None else None


def parse_hangs(text: str) -> list[dict]:
    """`potential-hangs`: each hang's start (seconds into the recording),
    duration, Instruments' kind ("Severe Hang", "Hang", "Microhang") and thread."""
    rows, refs = _rows(text)
    hangs = []
    for row in rows:
        hangs.append({
            "start_s": _seconds(refs, row.find("start")),
            "duration_ms": _ms(refs, row.find("duration")),
            "kind": refs.fmt(row.find("hang-type")),
            "thread": refs.fmt(row.find("thread")),
        })
    return hangs


def parse_hitches(text: str) -> list[dict]:
    """`hitches`: each hitch's start, duration, process and Instruments' own
    explanation of it ("Potentially expensive render, 24 offscreen passes")."""
    rows, refs = _rows(text)
    hitches = []
    for row in rows:
        hitches.append({
            "start_s": _seconds(refs, row.find("start")),
            "duration_ms": _ms(refs, row.find("duration")),
            "process": refs.fmt(row.find("process")),
            "explanation": refs.fmt(row.find("narrative-description")),
        })
    return hitches


def parse_launch_phases(text: str) -> dict:
    """`life-cycle-period`: the app's launch, phase by phase, with
    Instruments' explanation of each ("The system frameworks took 52.07 ms to
    initialize..."). `first_frame_ms` is when "Initial Frame Rendering" ended,
    counted from the first phase: the launch as the user sees it. Measured:
    a physical device records these, a simulator records none."""
    rows, refs = _rows(text)
    phases = []
    for row in rows:
        phases.append({
            "start_s": _seconds(refs, row.find("start")),
            "duration_ms": _ms(refs, row.find("duration")),
            "phase": refs.fmt(row.find("period")),
            "explanation": refs.fmt(row.find("narrative")),
        })
    first_frame_ms = None
    known = [p for p in phases if p["start_s"] is not None]
    for p in known:
        if p["phase"] and "Initial Frame Rendering" in p["phase"] and p["duration_ms"] is not None:
            since_start = (p["start_s"] - known[0]["start_s"]) * 1000
            first_frame_ms = round(since_start + p["duration_ms"], 1)
    return {"phases": phases, "first_frame_ms": first_frame_ms}


def parse_time_profile(text: str, process: str | None, top: int = 10) -> dict:
    """`time-profile`: the functions most often on CPU.

    `top_functions` counts the innermost frame of every sample, which is
    where time is spent. `top_app_functions` counts the app's own innermost
    frame in each sample, the app code nearest that time: a hot system call
    made from the app's loop shows the loop. (Counting every app frame in a
    stack ranks `main` first at 99%, which says nothing.) Only samples from
    `process` count, when it is given.
    """
    rows, refs = _rows(text)
    leaves: Counter = Counter()
    app: Counter = Counter()
    samples = 0
    for row in rows:
        if process is not None:
            proc = refs.fmt(row.find("process")) or ""
            if not proc.startswith(f"{process} ("):
                continue
        backtrace = refs(row.find("stack"))
        if backtrace is None:
            continue
        frames = [refs(f) for f in backtrace.findall("frame")]
        if not frames:
            continue
        samples += 1
        leaf = frames[0]
        leaves[(leaf.attrib.get("name", "?"), _binary(refs, leaf))] += 1
        for frame in frames:              # innermost first
            binary = refs(frame.find("binary"))
            if binary is not None and APP_CONTAINER in binary.attrib.get("path", "").lower():
                app[(frame.attrib.get("name", "?"), binary.attrib.get("name"))] += 1
                break

    def ranked(counter: Counter) -> list[dict]:
        return [{"function": f, "binary": b, "samples": n,
                 "percent": round(n / samples * 100, 1)} for (f, b), n in counter.most_common(top)]

    return {"samples": samples, "top_functions": ranked(leaves),
            "top_app_functions": ranked(app)}


def _binary(refs: _Refs, frame: ET.Element) -> str | None:
    binary = refs(frame.find("binary"))
    return binary.attrib.get("name") if binary is not None else None


# -- triage (xctrace 27.2) ----------------------------------------------------

#: A hang's main thread averaging less CPU than this was mostly waiting
#: (blocked); at or above BUSY_PERCENT, mostly working (busy). Between, both.
BLOCKED_PERCENT = 20.0
BUSY_PERCENT = 50.0
#: A heaviest stack keeps this many frames from the app's end and the leaf's.
STACK_HEAD = 6
STACK_TAIL = 6

_UNITS_MS = {"ns": 1e-6, "µs": 1e-3, "us": 1e-3, "ms": 1.0, "s": 1000.0, "min": 60000.0}
_DURATION = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*(ns|µs|us|ms|s|min)$")
_SHOW = re.compile(r'--track "(?P<track>[^"]+)" --summary "Summary: CPU Usage" '
                   r'--time-start (?P<start>[0-9]+)ns --duration (?P<duration>[0-9]+)ns')
_ROW = re.compile(r"^(?P<branch>[├└]─ )(?P<name>\S(?:.*?\S)?)\s{2,}(?P<count>[0-9]+)\s+"
                  r"(?P<duration>[0-9.]+ (?:ns|µs|us|ms|s|min))\b")


def duration_ms(text: str) -> float | None:
    """"12.00 s", "500.02 ms", "292 ns" in milliseconds; None when not one."""
    m = _DURATION.match(text.strip())
    return round(float(m.group(1)) * _UNITS_MS[m.group(2)], 6) if m else None


def _clock_s(text: str) -> float | None:
    """triage's "Start Time: 00:22.916.005" -- [hh:]mm:ss.mmm[.uuu] -- in seconds."""
    parts = text.strip().split(":")
    try:
        head = [int(p) for p in parts[:-1]]
        sec, *fraction = (int(x) for x in parts[-1].split("."))
    except ValueError:
        return None
    if len(fraction) > 3:
        return None
    minutes = 0
    for h in head:
        minutes = minutes * 60 + h
    return round(minutes * 60 + sec + sum(f / 1000 ** (i + 1) for i, f in enumerate(fraction)), 6)


def parse_triage(text: str) -> dict:
    """`xctrace triage --style hangs` output: the tiers it counted, and per
    hang its start, duration, tier, main-thread CPU, system calls and where
    to look closer. A section it printed "N/A" for is None -- not recorded --
    and one with no rows is [], so "none recorded" stays apart from "made
    none"."""
    tiers: dict[str, int] = {}
    hangs: list[dict] = []
    blocks = re.split(r"^=+Hang #\d+=+$", text, flags=re.M)
    summary, per_hang = blocks[0], blocks[1:]
    for line in summary.splitlines():
        m = re.match(r"^[├└]─ (.+?)\s{2,}([0-9]+)\s", line)
        if m:
            tiers[m.group(1)] = int(m.group(2))
    for block in per_hang:
        hang: dict = {"start_s": None, "duration_ms": None, "tier": None,
                      "main_thread_cpu": None, "system_calls": None, "window": None}
        for line in block.splitlines():
            if line.startswith("Start Time:"):
                hang["start_s"] = _clock_s(line.split(":", 1)[1])
            elif line.startswith("Duration:"):
                hang["duration_ms"] = duration_ms(line.split(":", 1)[1])
            elif line.startswith("Hang Type:"):
                hang["tier"] = line.split(":", 1)[1].strip()
        cpu = re.search(r"^CPU Usage of Main Thread.*\n.*\n\* All \*\s+([0-9.]+)%\s+([0-9.]+)%"
                        r"\s+([0-9.]+)%", block, flags=re.M)
        if cpu:
            hang["main_thread_cpu"] = {"avg_percent": float(cpu.group(1)),
                                       "max_percent": float(cpu.group(3))}
        show = _SHOW.search(block)
        if show:
            hang["window"] = {"track": show.group("track"), "start_ns": int(show.group("start")),
                              "duration_ns": int(show.group("duration"))}
        calls = re.search(r"^Summary of System Calls(?P<head>.*)$(?P<body>(?:\n(?!Run `|$).*)*)",
                          block, flags=re.M)
        if calls and "N/A" not in calls.group("head"):
            rows = []
            for line in calls.group("body").splitlines():
                m = _ROW.match(line)
                if m:
                    rows.append({"call": m.group("name").strip(), "count": int(m.group("count")),
                                 "duration_ms": duration_ms(m.group("duration"))})
            hang["system_calls"] = rows
        hangs.append(hang)
    return {"tiers": tiers, "hangs": hangs}


def nature(cpu: dict | None) -> str | None:
    """"blocked", "busy" or "mixed", by the main thread's average CPU."""
    if not cpu:
        return None
    avg = cpu["avg_percent"]
    return "blocked" if avg < BLOCKED_PERCENT else "busy" if avg >= BUSY_PERCENT else "mixed"


def parse_heaviest(markdown: str, app: str | None) -> list[str] | None:
    """The heaviest stack of an `xctrace show --format markdown` call tree,
    from the app's own innermost frames down: "symbol (library)" each. The
    frames above the app's -- the run loop, UIKit's dispatch -- are the same
    for every hang and say nothing. When the app's only frames on the path
    are its entry point (`main` and what it calls to start UIKit), the hang
    ran in no code of the app's own, and the stack is the leaf's end alone.
    None when the tree had no rows."""
    lines = [ln for ln in markdown.splitlines() if ln.startswith("|")]
    if len(lines) < 3:
        return None
    header = [c.strip() for c in lines[0].strip("|").split("|")]
    try:
        lib_i, sym_i = header.index("Library Name"), header.index("Symbol Names")
    except ValueError:
        return None
    frames = []
    for line in lines[2:]:
        # Symbol Names is the last column and can hold a "|" (`operator|`), so
        # it takes the rest of the row; strip("|") would also eat the empty
        # first cell of every row that is not on the heaviest path.
        cells = line.removeprefix("|").removesuffix("|").split("|", len(header) - 1)
        if len(cells) == len(header) and cells[0].strip() == "*":
            frames.append((cells[sym_i].strip(), cells[lib_i].strip()))
    if not frames:
        return None
    # A Debug build since Xcode 16 keeps the app's code in <App>.debug.dylib,
    # beside a stub executable (Xcode's ENABLE_DEBUG_DYLIB; not measured here).
    mine = [i for i, (_sym, lib) in enumerate(frames) if app and lib in (app, f"{app}.debug.dylib")]
    start = None
    if mine:
        start = mine[-1]
        while start - 1 in mine:
            start -= 1
        # Measured on an iPhone: two of three busy hangs' heaviest paths had
        # no app frame but main, AppDelegate.$main and UIApplicationDelegate.main.
        if any(sym == "main" for sym, _lib in frames[start:mine[-1] + 1]):
            start = None
    if start is None:
        start = max(0, len(frames) - STACK_HEAD - STACK_TAIL)
    stack = [_frame(sym, lib) for sym, lib in frames[start:]]
    if len(stack) > STACK_HEAD + STACK_TAIL + 1:
        # Measured: a busy main thread's heaviest path ran 50 frames below the
        # app's, most of them unsymbolicated system addresses. Whose code it
        # was and what the CPU was doing at the leaf are the two ends.
        hidden = len(stack) - STACK_HEAD - STACK_TAIL
        stack = [*stack[:STACK_HEAD], f"... {hidden} frames ...", *stack[-STACK_TAIL:]]
    return stack


def _frame(sym: str, lib: str) -> str:
    """"symbol (library)". An unsymbolicated frame comes as
    "0x185028f24 (UIKitCore +0x228f87) <B884823E-...>": it names its library
    already, and the image UUID is for a symbolicator, not a reader."""
    if sym.startswith("0x"):
        sym = re.sub(r" <[0-9A-F-]+>$", "", sym)
        if "(" in sym:
            return sym
    return f"{sym} ({lib})" if lib else sym


# -- a memory profile (#616) ---------------------------------------------------
#
# Measured on a simulator (Xcode 27.2) with the probe app's Diag tab: two taps
# of "Leak memory" (100 retain cycles of ProbeLeakNode each) found 398
# ProbeLeakNode, with their payloads; the 10 MB "Grow memory" keeps showed as
# persistent _ContiguousArrayStorage<UInt8>, not as a leak. Leaks checks every
# 10 s and not at the stop: a leak made just before stopping was not found,
# one made 12 s before was (160 of 200).

#: Statistics rows that total others, not a category of their own.
_TOTAL_ROWS = ("All Heap & Anonymous VM", "All Heap Allocations", "All Anonymous VM")


def _detail_rows(text: str) -> list[dict[str, str]]:
    root = ET.fromstring(text)
    node = root.find("node")
    if node is None:
        # A path that matched nothing prints an empty result: that is "not
        # read", not "none".
        raise ValueError("the export returned no detail")
    return [dict(row.attrib) for row in node.iter("row")]


def _int(row: dict[str, str], key: str) -> int:
    try:
        return int(row[key])
    except (KeyError, ValueError) as e:
        raise ValueError(f"a row has no {key}: {row}") from e


def parse_leaks(text: str, limit: int) -> dict:
    """The Leaks detail, by what leaked. A leak's type is what names the
    app's code: its responsible frame is the allocator for a Swift object
    (`swift_slowAlloc`, measured), so that is given only beside it."""
    by_type: dict[str, dict] = {}
    frames: dict[str, Counter] = {}
    for row in _detail_rows(text):
        name = row.get("leaked-object") or "?"
        entry = by_type.setdefault(name, {"type": name, "count": 0, "bytes": 0})
        entry["count"] += _int(row, "count")
        entry["bytes"] += _int(row, "size")
        frames.setdefault(name, Counter())[
            (row.get("responsible-frame") or None, row.get("responsible-library") or None)] += 1
    for name, entry in by_type.items():
        frame, library = frames[name].most_common(1)[0][0]
        entry["responsible_frame"], entry["responsible_library"] = frame, library
    types = sorted(by_type.values(), key=lambda e: (-e["bytes"], e["type"]))
    return {"count": sum(e["count"] for e in types), "bytes": sum(e["bytes"] for e in types),
            "types_count": len(types), "types": types[:limit]}


def parse_allocation_stats(text: str, limit: int) -> dict:
    """Allocations' Statistics: the totals, what persists (still allocated
    when the recording stopped), and what churns (allocated and freed)."""
    rows = _detail_rows(text)
    total = next((r for r in rows if r.get("category") == _TOTAL_ROWS[0]), None)
    if total is None:
        raise ValueError(f"the statistics have no {_TOTAL_ROWS[0]!r} row")
    categories = [r for r in rows if r.get("category") not in _TOTAL_ROWS]
    persistent = sorted(categories, key=lambda r: -_int(r, "persistent-bytes"))
    churn = sorted(categories, key=lambda r: -_int(r, "transient-bytes"))
    return {
        "persistent_bytes": _int(total, "persistent-bytes"),
        "persistent_count": _int(total, "count-persistent"),
        "transient_bytes": _int(total, "transient-bytes"),
        "total_bytes": _int(total, "total-bytes"),
        "allocations": _int(total, "count-total"),
        "persistent": [{"category": r["category"], "bytes": _int(r, "persistent-bytes"),
                        "count": _int(r, "count-persistent")}
                       for r in persistent[:limit] if _int(r, "persistent-bytes")],
        "churn": [{"category": r["category"], "bytes": _int(r, "transient-bytes"),
                   "count": _int(r, "count-transient")}
                  for r in churn[:limit] if _int(r, "transient-bytes")],
    }


# -- reading `xctrace show` --------------------------------------------------

#: How many rows a detail read keeps in a summary.
DETAIL_ROWS = 20
#: The longest any one value is kept, in characters: a SwiftUI description
#: or view hierarchy runs to thousands.
DETAIL_VALUE_CHARS = 300
_TREE_PREFIX = re.compile(r"^[\s│]*(?:[├└]─\s)?")
_UNITS = {"ns": 1e-9, "µs": 1e-6, "us": 1e-6, "ms": 1e-3, "s": 1.0, "min": 60.0}


def _short(value: str) -> str:
    value = value.strip()
    return value if len(value) <= DETAIL_VALUE_CHARS else value[:DETAIL_VALUE_CHARS - 1] + "…"


def parse_summary_tree(text: str, depth: int) -> list[dict]:
    """A `show` summary, printed as text: a header row of column titles, then
    one row per node, its ID's suffix its depth (`459624:1`) and its label
    drawn as a tree. Rows down to `depth` are kept, each with its columns by
    title. The columns are two or more spaces apart, and a label never holds
    two spaces running (measured on the summaries the presets read)."""
    lines = [line for line in text.splitlines() if line.strip()]
    header = next((i for i, line in enumerate(lines) if line.startswith("ID ")
                   and len(re.split(r"\s{2,}", line.strip())) >= 2), None)
    if header is None:
        raise ValueError("the summary has no header row")
    titles = re.split(r"\s{2,}", lines[header].strip())
    rows = []
    for line in lines[header + 1:]:
        node, _, rest = line.partition(" ")
        level = node.rpartition(":")[2]
        if not level.isdigit():
            break                       # the focus list xctrace prints after the table
        if int(level) > depth:
            continue
        body = _TREE_PREFIX.sub("", rest.lstrip(" "), count=1)
        values = re.split(r"\s{2,}", body.strip())
        row = {"depth": int(level)}
        for title, value in zip(titles[1:], values, strict=False):
            row[title] = _short(value)
        rows.append(row)
    return rows


def parse_markdown_rows(text: str) -> tuple[list[str], list[dict], int]:
    """A `show` list printed as markdown: its column titles, one dict per row
    by title, and how many rows could not be read.

    xctrace does not escape a `|` inside a cell (see parse_heaviest), so a
    row with more cells than titles cannot be told apart: which column the
    extra text belongs to is unknown, and guessing would put values under
    the wrong titles. Such a row is counted, not kept (review)."""
    lines = [line for line in text.splitlines() if line.startswith("|")]
    if len(lines) < 2:
        if "No Data" in text:
            return [], [], 0
        if not text.strip():
            # Not "no rows": xctrace said nothing at all (review).
            raise ValueError("xctrace printed nothing for it")
        raise ValueError("the list is not a table")
    titles = [t.strip() for t in lines[0].strip().removeprefix("|").removesuffix("|").split("|")]
    rows, unreadable = [], 0
    for line in lines[2:]:
        cells = line.strip().removeprefix("|").removesuffix("|").split("|")
        if len(cells) != len(titles):
            unreadable += 1
            continue
        rows.append(dict(zip(titles, (c.strip() for c in cells), strict=True)))
    return titles, rows, unreadable


def seconds(value: str) -> float | None:
    """A duration as xctrace prints it ("4.97 ms", "83 ns", "1.2 s"), in seconds."""
    m = re.fullmatch(r"([\d.,]+)\s*(ns|µs|us|ms|s|min)", value.strip())
    if not m:
        return None
    return float(m.group(1).replace(",", "")) * _UNITS[m.group(2)]


def read_detail(read: DetailRead, text: str) -> dict:
    """One section of a show-based summary: its rows, how many there were,
    and how to ask query_profile for the rest."""
    unreadable = 0
    if read.kind == "summary":
        rows = parse_summary_tree(text, read.depth)
    else:
        titles, rows, unreadable = parse_markdown_rows(text)
        if titles:
            # A misnamed column would read as blanks and leave the order
            # unsorted, looking like an answer -- or, with no rows, as an
            # empty list (review). Only "No Data" has no titles.
            wanted = {*read.columns, *filter(None, (read.sort_by, read.app_only))}
            if missing := sorted(wanted - set(titles)):
                raise ValueError(f"the list has no {', '.join(missing)} column; "
                                 f"it has {', '.join(titles)}")
        if read.app_only:
            rows = [r for r in rows if not r.get(read.app_only, "").startswith("com.apple.")]
        if read.sort_by:
            rows.sort(key=lambda r: -(seconds(r.get(read.sort_by, "")) or 0.0))
        if read.columns:
            rows = [{c: r.get(c, "") for c in read.columns} for r in rows]
        rows = [{k: _short(v) for k, v in r.items()} for r in rows]
    query = {"what": "show", "track": read.track,
             ("list" if read.kind == "list" else "summary"): read.name}
    got = {"about": read.about, "rows": rows[:DETAIL_ROWS], "rows_count": len(rows),
           "query": query}
    if unreadable:
        got["rows_unreadable"] = unreadable
        got["unreadable_why"] = ("a cell held a '|', which xctrace does not escape, so its "
                                 "columns could not be told apart; the query reads them as "
                                 "printed")
    return got


#: Frames shown of each leak's stack, from the first in the app's own binary.
LEAK_STACK_FRAMES = 10
#: Distinct stacks shown for each type that leaked, most leaks first.
LEAK_STACKS_PER_TYPE = 3


def leak_addresses(text: str) -> dict[str, str]:
    """The Leaks detail's leaked addresses, each with what leaked there."""
    return {row["address"]: row.get("leaked-object") or "?"
            for row in _detail_rows(text) if row.get("address")}


class AllocationBacktraces:
    """Reads Allocations List as it streams out of `xctrace export`, keeping
    only the backtraces of the addresses asked for. The export is large --
    measured 206 MB for 40 s on a simulator, 166,377 allocations -- so it is
    parsed in pieces and each row dropped once read (42 MB at most, 4.4 s).

    Frames and binaries are written once with an `id` and then by `ref`, in
    the order they first appear, so every one is kept: a row's frames may be
    defined by any row before it."""

    def __init__(self, addresses: set[str]) -> None:
        self._wanted = addresses
        self._parser = ET.XMLPullParser(events=("end",))
        self._frames: dict[str, tuple[str, str | None]] = {}
        self._binaries: dict[str, str] = {}
        self.rows = 0
        self.saw_node = False
        #: The app's binary as this recording loaded it, to name a stripped
        #: build's frames (#616 item 4).
        self.app_image = None
        #: address -> frames, innermost first: (function, binary name)
        self.stacks: dict[str, list[tuple[str, str | None]]] = {}

    def feed(self, data: bytes) -> None:
        self._parser.feed(data)
        self._drain()

    def close(self) -> None:
        self._parser.close()
        self._drain()

    def _drain(self) -> None:
        for _event, el in self._parser.read_events():
            tag = el.tag
            if tag == "binary":
                if el.get("id") is not None:
                    self._binaries[el.get("id")] = el.get("name") or "?"
                    if self.app_image is None and APP_CONTAINER in (el.get("path") or "").lower():
                        try:
                            self.app_image = AppImage(
                                el.get("name") or "?", normalise_uuid(el.get("UUID") or ""),
                                int(el.get("load-addr") or "", 16))
                        except ValueError:
                            pass
            elif tag == "frame":
                if el.get("id") is not None:
                    binary = el.find("binary")
                    ref = None if binary is None else (binary.get("id") or binary.get("ref"))
                    self._frames[el.get("id")] = (el.get("name") or "?", ref)
            elif tag == "row":
                self.rows += 1
                address = el.get("address")
                if address in self._wanted:
                    backtrace = el.find("backtrace")
                    self.stacks[address] = [
                        self._frame(f.get("id") or f.get("ref"))
                        for f in (backtrace if backtrace is not None else ())]
                el.clear()
            elif tag == "node":
                self.saw_node = True
                el.clear()

    def _frame(self, key: str | None) -> tuple[str, str | None]:
        name, binary = self._frames.get(key or "", ("?", None))
        return name, self._binaries.get(binary or "")


def leak_stacks(leaks: dict[str, str], stacks: dict[str, list[tuple[str, str | None]]],
                app_binary: str | None) -> dict:
    """Each type that leaked, with where it was allocated: the stack from the
    first frame in the app's own binary, since the frames above it are the
    allocator's (`swift_slowAlloc` for a Swift object, measured), and the
    distinct stacks of one type, most leaks first."""
    by_type: dict[str, Counter] = {}
    unmatched = 0
    for address, kind in leaks.items():
        frames = stacks.get(address)
        if frames is None:
            unmatched += 1
            continue
        # A Debug build since Xcode 16 keeps the app's code in
        # <App>.debug.dylib (ENABLE_DEBUG_DYLIB), as the hang stacks allow too.
        start = next((i for i, (_n, b) in enumerate(frames)
                      if app_binary and b in (app_binary, f"{app_binary}.debug.dylib")), None)
        shown = tuple(frames[start or 0:][:LEAK_STACK_FRAMES])
        by_type.setdefault(kind, Counter())[(start is not None, shown)] += 1
    types = []
    for kind, counter in by_type.items():
        types.append({
            "type": kind, "count": sum(counter.values()), "stacks_count": len(counter),
            "stacks": [{"count": n, "in_app": in_app,
                        "frames": [{"function": f, "binary": b} for f, b in frames]}
                       for (in_app, frames), n in counter.most_common(LEAK_STACKS_PER_TYPE)]})
    types.sort(key=lambda t: (-t["count"], t["type"]))
    return {"app_binary": app_binary, "leaks": len(leaks), "matched": len(leaks) - unmatched,
            "unmatched": unmatched, "types": types}


def render_leak_stacks(result: dict) -> str:
    """The leak stacks as text to read: a type, then each stack under it."""
    lines = []
    for t in result["types"]:
        lines.append(f"{t['type']}: {t['count']} leaked, {t['stacks_count']} distinct "
                     f"stack{'s' if t['stacks_count'] != 1 else ''}")
        for s in t["stacks"]:
            where = "" if s["in_app"] else " (no frame in the app's binary; from the top)"
            lines.append(f"  {s['count']}x{where}")
            lines += [f"    {f['function']}  [{f['binary'] or '?'}]" for f in s["frames"]]
    return "\n".join(lines)
