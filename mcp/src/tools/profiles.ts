import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { createWriteStream } from "node:fs";
import { mkdir, rename, rm, stat } from "node:fs/promises";
import { join, resolve } from "node:path";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { discoverServer } from "../config.js";
import { apiRequest, quernHeaders, serverFetch } from "../http.js";
import { strictParams, errorText } from "./helpers.js";

function answer(data: unknown) {
  return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
}

function failure(e: unknown) {
  return {
    content: [{ type: "text" as const, text: errorText(e) }],
    isError: true,
  };
}

const PROFILE_ID = /^prof_[0-9a-f]{12}$/;

function checkId(profile_id: string): string {
  // The server's ids only: the default dest is built from one (see download_recording).
  if (!PROFILE_ID.test(profile_id)) {
    throw new Error(`${JSON.stringify(profile_id)} is not a profile id (prof_ and 12 hex digits, from start_profile)`);
  }
  return encodeURIComponent(profile_id);
}

export function registerProfileTools(server: McpServer): void {
  server.registerTool("start_profile", {
    description: `Record an app to find hangs, slow frames and where CPU time goes: an iOS app with Instruments (xctrace) on a simulator or a physical device, or an Android app with perfetto on an emulator or phone.

**On iOS this relaunches the app** (on a simulator, attach: true records it as it is instead). xctrace launches it for the profile and terminates it when the profile stops, so whatever was on screen is lost; relaunch it afterwards. It launches slowly under Instruments: wait for its first screen (wait_for_element) before driving it (tap_element, swipe, ...), then call stop_profile, or let time_limit_s end it.

preset: hangs (default; main-thread hangs, each with what the thread was doing: its CPU samples if busy, the system call it waited in if blocked), cpu (where CPU time goes), hitches (dropped or late frames, with Instruments' explanation of each; physical devices only, xctrace refuses it on simulators), launch (the App Launch template), memory (Allocations and Leaks: what leaked, what memory the app keeps, and what it allocates and frees; up to 120 s, since its trace grows fast (~150 MB in 40 s on a simulator), and not with window_s). Leaks checks the heap every 10 s and not at the stop, so wait 10 s or more after doing what leaks before calling stop_profile.

More iOS presets, each an Instruments template whose summary is the first rows of the details that matter, each with the query_profile call for the rest: swiftui (view body updates, the long ones first; physical devices only, since simulators record no SwiftUI data; up to 60 s, ~200 MB in 35 s, and not with window_s, which does not shorten it), concurrency (Swift tasks' time in each state, and the actors that ran, plus hangs and CPU), signposts (the app's own os_signpost intervals, longest first, Apple's subsystems left out), files (file system calls and Instruments' suggestions about them), coredata (fetches, saves and faults, slowest first), power (power impact by CPU, GPU, display and networking, and the thermal state; physical devices only).

**Android:** perfetto records the whole device and the app is NOT relaunched -- drive it as it is. presets: hangs (default; input the app left unanswered, frames, CPU, slowest slices), frames (with why each late frame was late, Android 12+), cpu. The deep summary needs trace_processor, which quern downloads on first use (pinned, checksum-verified, ~15 MB) while the first profile records; the answer's trace_processor field and notes say whether it is installed, downloading, failed or turned off, and without it the summary is what the device reported (gfxinfo frames, InputDispatcher hangs when logcat is captured, CPU from /proc).

**A stripped build (iOS; an archive's, a TestFlight build's):** xctrace names the app's frames from its dSYM only if Spotlight has indexed it, and otherwise leaves them bare addresses (measured). quern then names them itself from the dSYM: the one in dsym_path, or one found by the binary's UUID in quern's build records or by Spotlight. The summary's symbols says how many were bare and named, and what to do when none was found.

**Waiting for something rare (iOS):** set window_s (5 to 60) and a long time_limit_s (up to 1800): only the end of the recording is kept, so stop_profile as soon as the problem shows. The summary's window says how much was kept.

One profile per device at a time; the device must be reserved by this session when the server is shared. Kept profiles share a disk budget (config.json profiles.max_mb, default 2048); starting one may remove the oldest finished ones, and the answer says which.`,
    inputSchema: strictParams({
      bundle_id: z.string().min(1).describe("Bundle id (iOS) or package (Android) of the app to record. On iOS xctrace launches it; on Android it is not launched -- it must be running, or be launched during the profile, for the trace to hold its work"),
      udid: z.string().optional().describe("Target device UDID (defaults to the active device)"),
      preset: z.enum(["hangs", "cpu", "hitches", "launch", "memory", "swiftui", "concurrency", "signposts", "files", "coredata", "power", "frames"]).optional().describe("What to record (default hangs). frames is Android only; the rest but hangs and cpu are iOS only, and hitches, swiftui and power physical devices only"),
      time_limit_s: z.number().int().min(1).max(1800).optional().describe("Stop by itself after this many seconds (default 30; up to 300, or 1800 with window_s; up to 120 with the memory preset, 60 with swiftui)"),
      window_s: z.number().int().min(5).max(60).optional().describe("iOS only. A flight recorder: keep only the last window_s to 2 x window_s seconds before the stop, so the profile can run up to 30 minutes waiting for a rare hang, and stop_profile right after it. Times in the summary then count from the start of what was kept. Must be shorter than time_limit_s; not with the launch preset, whose launch falls before what is kept, nor memory or swiftui, which it does not shorten"),
      attach: z.boolean().optional().describe("iOS simulators only. Record the app as it is running, without relaunching it, and leave it running at the stop (xctrace --attach). It must be running already (launch_app). Not on a physical iPhone, where xctrace cannot find a running app's process (measured), and not with the launch preset or env"),
      dsym_path: z.string().min(1).optional().describe("iOS only, owner key only. The app's dSYM -- a .dSYM, its DWARF file, or a folder of them -- to name a stripped build's own frames in the summary. Not needed for a Debug or plain Release build, whose binary names them, nor when Spotlight has the dSYM indexed"),
      env: z.record(z.string().regex(/^[A-Za-z_][A-Za-z0-9_]*$/), z.string().max(4096)).optional().describe("iOS only. Environment variables for the launched app, such as a feature flag: {\"NAME\": \"value\"}, up to 32. The profile shows their names (env_names), not their values, but the values are not secret: xctrace takes them as process arguments, which anyone on the server's Mac can list while it records, and writes them into the trace, so download_profile hands them out. Don't pass secrets here. The memory preset needs none: Allocations records each allocation's stack itself"),
    }),
  }, async (args) => {
    try {
      // Launching on a device and waiting for xctrace to say it is recording
      // can take most of a minute.
      return answer(await apiRequest("POST", "/api/v1/profiles", undefined, args, 150_000));
    } catch (e) {
      return failure(e);
    }
  });

  server.registerTool("stop_profile", {
    description: `Stop a profile early, wait for xctrace to finish the trace, and return its summary. This can take a minute or more: xctrace finalises the trace (13 s measured for 30 s of recording; 102 s for an iPhone hitches profile), then quern reads its tables. If it is not done within 4 minutes the answer is a 504, and the profile carries on finishing: read it later with get_profile. A 503 means quern could not tell whether xctrace was still running; ask again.

summary.hangs lists main-thread hangs: start_s (seconds into the recording), duration_ms, kind (Severe Hang, Hang, Microhang). A hang in the first few seconds can be the app's own cold launch. With Xcode 27.2, xctrace triage reads the 10 longest further (summary.hangs_triaged says how many): tier, main_thread_cpu, and nature -- blocked (the thread waited: look at system_calls and stack, not CPU), busy (it computed: stack is its CPU samples) or mixed; system_calls, the calls it waited in; and for the longest three, stack, the main thread's heaviest stack over the hang from the app's own frames down (or the leaf end alone when no app code but main was on it), with stack_from saying whether it came from system calls or CPU samples. A blocked hang in a profile without System Call Trace (recorded by the hangs preset) has no stack, and stack_note says why; summary.hang_tiers counts hangs by tier, and an older Xcode gives unavailable.triage instead. summary.hitches lists late frames with Instruments' explanation. summary.time_profile has top_functions (where CPU time was spent) and top_app_functions (the app's own code nearest that time). With the launch preset, summary.launch has the launch phases with Instruments' explanation of each, and first_frame_ms, when the first frame was drawn; a physical device records these, a simulator none. With the memory preset, summary.leaks has what Leaks found by type (count, bytes, responsible_library; the type names the app's code; a leak in the last 10 s before the stop is missed), and summary.allocations the app's heap: persistent_bytes (still allocated at the stop), transient_bytes (allocated and freed), and the categories that persist most (persistent) and churn most (churn); its summary has no hangs, hitches or time_profile. A section the template did not record, or that could not be read, is null with its reason in summary.unavailable: no hangs found ([]) and hangs not read (null) are different answers.

**Android summaries:** summary.hangs lists input the app left unanswered for 250 ms or more (start_s, duration_ms; hangs_source says whether from the trace or InputDispatcher's logcat reports), summary.frames the main thread's frame times (count, p50/p90/p99/max, over_budget) or gfxinfo's counts, summary.frame_timeline (Android 12+) the app's frames as SurfaceFlinger judged them: jank_percent of all its frames, split into app_janky (the app's own fault), system_janky and unexplained_janky (late or dropped with no reason given), stuffed frames apart (added latency, not jank), by_cause and the worst janky_frames -- a frozen main thread draws no frames while frozen, so the hang itself is in hangs, and the frames just after it may be late here; read both, summary.cpu the app's CPU (by thread, from the trace), summary.slowest_slices its longest work, and summary.trace_processor whether the trace itself was read. summary.trace_data_loss, when present, means the trace is incomplete (trace_processor's loss stats, or a trace that ended early): its counts are mostly lower bounds (a lost input-queue reset can join two short waits into one false hang), and percentiles and jank_percent may be off in either direction.`,
    inputSchema: strictParams({
      profile_id: z.string().describe("The profile's id, from start_profile"),
    }),
  }, async ({ profile_id }) => {
    try {
      return answer(await apiRequest("POST", `/api/v1/profiles/${checkId(profile_id)}/stop`, undefined, undefined, 600_000));
    } catch (e) {
      return failure(e);
    }
  });

  server.registerTool("get_profile", {
    description: "A profile's state and, once finished, its summary -- the same as stop_profile returns. state is recording, finalizing (the trace is being finished and read: on iOS xctrace saving it, on Android quern copying it off the device; stopping it again does nothing), finished, or failed (iOS: xctrace did not save a whole trace, or it could not be read; Android: the trace could not be copied off the device, and error names where it is still kept there). Without profile_id, lists the kept profiles, oldest first, without summaries. A profile ended by its time limit finishes on its own; read it here.",
    inputSchema: strictParams({
      profile_id: z.string().optional().describe("A profile's id; omit to list them all"),
    }),
  }, async ({ profile_id }) => {
    try {
      const path = profile_id ? `/api/v1/profiles/${checkId(profile_id)}` : "/api/v1/profiles";
      return answer(await apiRequest("GET", path));
    } catch (e) {
      return failure(e);
    }
  });

  server.registerTool("query_profile", {
    description: `Ask xctrace about a finished iOS profile's trace where it is kept, on the server, without downloading it: xctrace's own toc, list tracks and show. Start with what="toc" (the default): it lists the trace's tracks, and the details each offers as [calltree], [summary] or [list] with their names. Then what="show" with that track and exactly one detail name. A track inside a process or thread comes from what="tracks" with a dynamic type toc lists, such as "Process/Thread".

A whole call tree is large: one 5 s simulator recording's was 1.8 MB, 17,000 rows, of which 84 carried 5% of the weight or more. Narrow it before reading: min_weight_percent (5 keeps the heavy rows), max_depth, a time window (time_start_s, duration_s; for a hang in get_profile's summary, time_start_s is its start_s and duration_s is its duration_ms / 1000), or functions such as hide-system-libraries or invert-calltree. Rows are marked with the heaviest stack and carry node ids that focus and xctrace's functions take. The answer is cut at max_chars (default 20,000) and says so in truncated and note. A summary prints as text, a call tree or list as markdown.

**Where did each leak come from?** For a memory profile, what="leak_stacks" gives each type that leaked with the stacks it was allocated from, starting at the first frame in the app's own binary (the summary's responsible_frame is the allocator for a Swift object). It reads every live allocation once, which is slow -- about a minute per 40 s recorded on a simulator -- and keeps the answer, so asking again is instant. It takes only max_chars and dsym_path.

**Bare addresses for the app's own frames** (the summary's symbols says so): a stripped build whose dSYM was not found. Give dsym_path (owner key only) and the app's frames in a show or leak_stacks answer are named from it, with symbols saying how many.

When xctrace refuses (a track or detail that is not there), the error is xctrace's own words, which name what is there (422). A profile still recording or finishing answers 409: ask again once get_profile says it has finished, and stop asking if it says failed, whose error says why. A query xctrace takes over 120 s to answer is a 504, and the same query will time out again: ask xctrace for less (a time window, filters, minimum_values, or, for a call tree, functions such as hide-system-libraries; max_depth and min_weight_percent cut the answer afterwards, so they don't make it faster) rather than repeating it; a toc or tracks query has nothing to narrow, so a 504 there means download_profile and Instruments. leak_stacks needs a profile recorded with the memory preset (422) and takes only max_chars and dsym_path (a narrowing parameter is a 422: drop it). Its first reads are bounded at 120 s and its Allocations read at 600 s; since it has nothing to narrow, a 504 at any of them means download_profile and open the trace in Instruments. iOS only: an Android profile is a perfetto trace, for download_profile and ui.perfetto.dev. A client key queries only its own profiles.`,
    inputSchema: strictParams({
      profile_id: z.string().describe("The profile's id, from start_profile or get_profile"),
      what: z.enum(["toc", "tracks", "show", "leak_stacks"]).optional().describe("toc (default): tracks and their details. tracks: the tracks of one dynamic type. show: one detail. leak_stacks: a memory profile's leaks, each with where it was allocated"),
      type: z.string().optional().describe('For what="tracks": a dynamic track shape from toc, e.g. "Process/Thread"'),
      track: z.string().optional().describe('For what="show": a track path from toc or tracks, e.g. "Time Profiler" or "Hangs"'),
      calltree: z.string().optional().describe('For what="show": a [calltree] detail name, e.g. "Profile"'),
      summary: z.string().optional().describe('For what="show": a [summary] detail name, e.g. "Summary: Hangs"'),
      list: z.string().optional().describe('For what="show": a [list] detail name, e.g. "Hangs"'),
      time_start_s: z.number().min(0).optional().describe("Show only from this many seconds into the recording"),
      duration_s: z.number().positive().optional().describe("Show only this many seconds, from time_start_s (or the start)"),
      functions: z.array(z.string()).max(16).optional().describe("xctrace call tree functions, in order: hide-system-libraries, invert-calltree, flatten-recursion, separate-by-thread, and the rest xctrace lists"),
      filters: z.array(z.string()).max(16).optional().describe('Keep rows whose column holds a value: "Column=value"'),
      minimum_values: z.array(z.string()).max(16).optional().describe('Summary or list rows at least this: "Duration=100ms"'),
      sort: z.string().optional().describe("Order rows by this column's title, largest first"),
      ascending: z.boolean().optional().describe("With sort: smallest first"),
      focus: z.string().optional().describe("A summary row's node id: follow its focus action to the detail behind it"),
      title: z.string().optional().describe("With focus: which focus action, when a row has several"),
      max_depth: z.number().int().min(1).optional().describe("A call tree: leave out rows deeper than this"),
      min_weight_percent: z.number().positive().max(100).optional().describe("A call tree: leave out rows lighter than this percentage of the tree shown -- a thread's own tree when track is a thread (e.g. 5)"),
      max_chars: z.number().int().min(500).max(200000).optional().describe("Cut the answer here (default 20000)"),
      dsym_path: z.string().min(1).optional().describe('For what="show" or "leak_stacks", owner key only: a stripped build\'s dSYM (a .dSYM, its DWARF file, or a folder of them), to name the app\'s bare frames'),
    }),
  }, async ({ profile_id, ...question }) => {
    try {
      const id = checkId(profile_id);
      // leak_stacks may read the toc and Leaks (120 s each at most) and then a
      // whole Allocations List (600 s): the wait here is longer than all three.
      const timeout = question.what === "leak_stacks" ? 900_000 : 150_000;
      const result = await apiRequest("GET", `/api/v1/profiles/${id}/query`, question, undefined,
        timeout) as { output: string } & Record<string, unknown>;
      const { output, ...meta } = result;
      return { content: [
        { type: "text" as const, text: JSON.stringify(meta, null, 2) },
        { type: "text" as const, text: output },
      ] };
    } catch (e) {
      return failure(e);
    }
  });

  server.registerTool("download_profile", {
    description: "Copy a profile to a directory on this machine: summary.json, its log and, once finished, the trace -- profile.trace.zip for iOS (unzip it and open profile.trace in Instruments), profile.pftrace for Android (open it at ui.perfetto.dev). A failed profile has no trace to download, only its log. For when the server is another machine. A client key downloads only its own profiles.",
    inputSchema: strictParams({
      profile_id: z.string().describe("The profile's id, from start_profile or get_profile"),
      dest: z.string().optional().describe("Directory to write into, on this machine (default ./quern-profiles/<id>); made if missing"),
    }),
  }, async ({ profile_id, dest }) => {
    try {
      const id = checkId(profile_id);
      const profile = await apiRequest("GET", `/api/v1/profiles/${id}`) as { state: string; files: string[] };
      if (profile.state === "recording" || profile.state === "finalizing") {
        throw new Error(`${profile_id} is still ${profile.state}; stop it or wait, then download`);
      }
      const target = resolve(dest ?? join("quern-profiles", profile_id));
      await mkdir(target, { recursive: true });
      const srv = discoverServer();
      const written: { name: string; bytes: number }[] = [];
      for (const name of profile.files) {
        const resp = await serverFetch(srv, `${srv.url}/api/v1/profiles/${id}/files/${encodeURIComponent(name)}`,
          { headers: quernHeaders(srv.apiKey) }, { noTimeouts: true });
        if (!resp.ok || !resp.body) {
          throw new Error(`HTTP ${resp.status}: ${await resp.text()} (downloading ${name})`);
        }
        const out = join(target, name);
        const part = `${out}.part`;
        try {
          await pipeline(Readable.fromWeb(resp.body as never), createWriteStream(part));
          const expected = Number(resp.headers.get("content-length") ?? NaN);
          const got = (await stat(part)).size;
          if (Number.isFinite(expected) && got !== expected) {
            throw new Error(`the server sent ${got} of ${expected} bytes of ${name}`);
          }
          await rename(part, out);
        } catch (e) {
          await rm(part, { force: true });
          throw e;
        }
        written.push({ name, bytes: (await stat(out)).size });
      }
      return answer({ profile_id, dest: target, files: written });
    } catch (e) {
      return failure(e);
    }
  });
}
