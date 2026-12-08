import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { createWriteStream } from "node:fs";
import { mkdir, rename, rm, stat } from "node:fs/promises";
import { basename, join, resolve } from "node:path";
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

export function registerRecordingTools(server: McpServer): void {
  server.registerTool("start_recording", {
    description: `Record one device's actions, network flows (full detail) and app logs to disk, for as long as a run lasts, until stop_recording. For a long run -- a CI suite of an hour or more -- whose start the in-memory buffers would have evicted by the time anyone looks.

Writes <output_dir>/events.jsonl as things arrive (flushed every second) and <output_dir>/manifest.json. No time limit, and it survives a quern restart: the file gets a gap line for the time quern was down rather than ending. The file says what it does not hold: a "dropped" line where the writer fell behind, a gap line for a restart, and stop_recording's "complete" is true only with neither -- and, with video, only when every movie was finished with a summary to join by.

By default only work positively identified as this device's is recorded; include_unattributed adds flows and lines quern cannot tie to any device, as get_trace does live. Read it back with get_trace(recording=<id or directory>) over any window.

gauges=<bundle id or package> also samples that app's CPU, memory and threads -- frames on Android, display FPS on a physical iPhone -- every gauge_interval_s, so get_trace gives each action its peaks: live while the recording runs, and from the file afterwards. One recording with gauges per device.`,
    inputSchema: strictParams({
      udid: z.string().describe("The device to record: simulator UDID, Android serial, or physical device UDID"),
      output_dir: z.string().optional().describe("Absolute directory to write into (created if missing; refused if it holds a recording). Default ~/.quern/recordings/<id>"),
      hosts: z.array(z.string()).optional().describe("Only flows to these hosts and their subdomains, or matching a glob over the whole host: *.s3.*.amazonaws.com"),
      exclude_hosts: z.array(z.string()).optional().describe("Drop flows to these hosts and their subdomains, e.g. analytics. A glob matches the whole host: *.s3.*.amazonaws.com"),
      kinds: z.array(z.enum(["actions", "flows", "logs"])).optional().describe("What to collect: any of actions (quern's own), flows (full detail), logs (app logs and crash reports). Default all; [\"flows\"] for network calls only"),
      include_unattributed: z.boolean().optional().describe("Also record flows and log lines tied to no device (default false)"),
      requested_by: z.string().trim().max(200).optional().describe("Who is asking, e.g. ci-ui-tests or the agent's name: kept with the recording, and list_recordings filters by it, so subsystems sharing a server can tell their runs apart. A label, not ownership"),
      allow_passthrough: z.boolean().optional().describe("Recording flows from a simulator under local capture or the system proxy first asks whether it trusts quern's CA: it installs it if auto_install_cert is set, and otherwise refuses with 428 -- a run that records no HTTPS looks fine and holds nothing -- unless this is set. Then, under local capture, its apps work and its HTTPS is not recorded; under the system proxy its HTTPS requests fail for the whole run. The response's simulator_tls and warnings say what is in effect; ask the user before passing this rather than installing the CA."),
      keyframes: z.array(z.enum(["actions", "requests"])).optional().describe("With video: what makes a seek point in the movie -- quern's actions, and each request the device starts (none within a second of another keyframe, so the requests an action sets off add none). Default both; a run quern does not drive, such as XCUITest, has requests and no actions. Request keyframes need flows in kinds; [] asks for none"),
      bodies: z.enum(["all", "errors", "none"]).optional().describe("Which flow bodies to keep; every flow's metadata is kept regardless. errors keeps response bodies only for non-2xx and unanswered requests -- what a failure needs, at a fraction of the size; a request's own body stays on its start line (bound it with max_body_bytes). Default all"),
      max_body_bytes: z.number().int().min(0).optional().describe("Keep at most this many bytes of each body; body_size still gives the full size"),
      exclude_content_types: z.array(z.string()).optional().describe("Drop bodies whose Content-Type starts with any of these, e.g. image/, text/html; the flows are kept"),
      redact: z.boolean().optional().describe("Redact secret headers, token-like query parameters and secret JSON or form body fields in the recorded flows, as every flow answer does (default true): a recording is often shared, and a redacted one cannot be un-redacted later. false records the real values, and the manifest says so (filters.redact); use it only for a recording that stays on this machine"),
      video: z.boolean().optional().describe("Simulators only: also record the screen to <output_dir>/video-<n>.mp4 (one movie per quern run), with keyframes at actions and requests (see keyframes); get_trace(recording=...) then gives each action and flow its {path, offset_s} in the movie. Refused, before anything is written, if the simulator is not booted or is already being filmed by another recording"),
      gauges: z.string().regex(/^[A-Za-z0-9_.-]+$/).optional().describe("Bundle id or package of an app to sample CPU, memory and threads of (plus frames on Android, display FPS on a physical iPhone) for the whole recording: get_trace then gives each action the peaks over it, with a null and its reason for anything not read. An app not running is sampled as not running until it starts"),
      gauge_interval_s: z.number().min(0.5).max(10).optional().describe("Seconds per gauge sample (default 1). Each sample's CPU is an average over the interval, so a shorter one resolves short actions better and asks more of the device"),
      viewer: z.boolean().optional().describe("With video: also return viewer_url, a link that plays the simulator live in a browser on another machine on the LAN, e.g. for a CI job to post. View-only, for this recording, and expires 10 minutes after it stops. Needs viewer.enabled in ~/.quern/config.json; when it is off the recording still starts, with viewer_url null and the reason in warnings. A client key may ask for one for its own recording while the server's remote.client_viewer_links is unset or true; any other value, or a config.json the server cannot read, refuses the call with 403"),
    }),
  }, async (args) => {
    try {
      return answer(await apiRequest("POST", "/api/v1/recordings", undefined, args));
    } catch (e) {
      return failure(e);
    }
  });

  server.registerTool("stop_recording", {
    description: `Stop a recording started with start_recording: writes what is still queued, a final "stopped" line and the manifest. Returns counts by kind, what was dropped, the gaps, and "complete" -- true only when nothing was dropped, quern never stopped during it, any video asked for was recorded and finished in full ("video_lost" says when a movie is why, and "warnings" which one), and every gauge sample asked for was read ("gauges_lost").`,
    inputSchema: strictParams({
      recording_id: z.string().describe("The id start_recording returned"),
    }),
  }, async ({ recording_id }) => {
    try {
      return answer(await apiRequest("POST", `/api/v1/recordings/${encodeURIComponent(recording_id)}/stop`));
    } catch (e) {
      return failure(e);
    }
  });

  server.registerTool("recording_keyframe", {
    description: `Ask a recording's movie for a keyframe now, so this moment is a seek point in it. For a moment quern does not see on its own -- a test reaching the step that matters, or something on screen worth jumping to later. Quern's actions and the device's requests already make seek points (see start_recording's keyframes). 409 when the recording is not filming.`,
    inputSchema: strictParams({
      recording_id: z.string().describe("The recording's id, from start_recording"),
      label: z.string().optional().describe("What this moment is, e.g. a test step; written into the recording as a mark"),
    }),
  }, async ({ recording_id, label }) => {
    try {
      return answer(await apiRequest("POST", `/api/v1/recordings/${encodeURIComponent(recording_id)}/keyframe`,
        undefined, label === undefined ? undefined : { label }));
    } catch (e) {
      return failure(e);
    }
  });

  server.registerTool("add_check", {
    description: `Write a check into a running recording, at this point in its path (#813): a step that looks rather than acts, so replay_path says "bug" while the condition holds and "fixed" once it does not. Call it when the bug is on screen. The check is read now before it is written, and refused (409) unless it reads as the bug -- a check that does not show the bug where it was written could only ever say fixed; record_anyway writes it regardless.

check and condition: element (exists, not_exists, visible, enabled, disabled, value_equals, value_contains; with label/label_contains/label_prefix/identifier/element_type, and value for value_*), screen (is, is_not; screen_name, by the loaded knowledge base, optionally app), app (running, not_running; bundle_id -- a crash is "not_running"), flow (seen, not_seen; flow: host, path_contains, method, status_min, status_max, has_error, scheme -- matched from the recording's start now, and from the replay's start in a replay; needs the proxy running; a simulator whose HTTPS is passed through can't show a request's absence unless scheme is "http"; on a phone a match can't be told from another device's, so it reads as could-not-tell).

means "reached" makes it a checkpoint instead: a replay that finds it not holding stops there as diverged, so a later bug check is not read as fixed on a screen the replay never reached. Each check waits up to timeout (default 5 s) for its condition, now and in a replay. A check is written into every recording taking this device's actions. Its strings land in the path file, which is meant to be shared: one naming text typed during the recording, or reading as a secret, is refused (400).

Also refused (409): a recording that has stopped or does not record actions -- start one that records actions; and a check this server cannot read now -- a screen check with no knowledge base loaded, a flow check with the proxy stopped: load_landmarks or start_proxy, then call again. A checkpoint (means "reached") is refused unless it reads as reached now, as a bug check is unless it reads as the bug; record_anyway writes either regardless.`,
    inputSchema: strictParams({
      recording_id: z.string().describe("The running recording's id, from start_recording"),
      check: z.enum(["element", "screen", "app", "flow"]).describe("What the check reads"),
      condition: z.string().describe("element: exists, not_exists, visible, enabled, disabled, value_equals, value_contains; screen: is, is_not; app: running, not_running; flow: seen, not_seen"),
      label: z.string().optional(),
      label_contains: z.string().optional(),
      label_prefix: z.string().optional(),
      identifier: z.string().optional(),
      element_type: z.string().optional(),
      value: z.string().optional().describe("For value_equals and value_contains"),
      screen_name: z.string().optional().describe("For a screen check: the screen's name in the knowledge base"),
      app: z.string().optional().describe("For a screen check: the knowledge base to identify against"),
      bundle_id: z.string().optional().describe("For an app check"),
      flow: z.object({
        host: z.string().optional(),
        path_contains: z.string().optional(),
        method: z.string().optional(),
        status_min: z.number().int().optional(),
        status_max: z.number().int().optional(),
        has_error: z.boolean().optional(),
        scheme: z.enum(["http", "https"]).optional(),
      }).strict().optional().describe("For a flow check: what the request must match"),
      means: z.enum(["bug", "reached"]).optional().describe("bug (default): holding is the bug showing. reached: a checkpoint"),
      timeout: z.number().min(0).max(60).optional().describe("Seconds the check waits for its condition (default 5)"),
      record_anyway: z.boolean().optional().describe("Write it even though it does not read as the bug now (or, for a checkpoint, as reached)"),
    }),
  }, async ({ recording_id, ...body }, extra) => {
    try {
      return answer(await apiRequest("POST", `/api/v1/recordings/${encodeURIComponent(recording_id)}/check`,
        undefined, body, undefined, undefined, extra.signal));
    } catch (e) {
      return failure(e);
    }
  });

  server.registerTool("get_recording", {
    description: `Read a recording's events -- any combination of actions, flows and logs -- for a window, in the order they were written, a page at a time. For the joined timeline (each action with the flows and logs it caused) use get_trace(recording=...) instead.

detail="summary" (the default here) gives one line per event: a flow's method, URL, status, error and time; an action's name, outcome and duration; a log's level, process and message. Read one flow in full with flow_id. Pages: pass next_cursor back as cursor until it is null. Markers come with every page: "dropped" where the writer fell behind, "paused"/"resumed" around a quern restart; "holes" lists what the recording says it does not hold in this window.`,
    inputSchema: strictParams({
      recording: z.string().describe("The recording's id, or the directory it wrote"),
      kinds: z.array(z.enum(["actions", "flows", "logs", "gauges"])).optional().describe("Which to read (default actions, flows and logs; gauges, a sample per interval, when named)"),
      since: z.string().optional().describe("Start (ISO 8601)"),
      until: z.string().optional().describe("End (ISO 8601)"),
      detail: z.enum(["summary", "full"]).optional().describe("summary (default) or full records with headers and bodies"),
      flow_id: z.string().optional().describe("Only this flow, in full"),
      cursor: z.number().int().min(0).optional().describe("next_cursor from the previous page"),
      limit: z.number().int().min(1).max(2000).optional().describe("Events per page (default 500)"),
    }),
  }, async ({ recording, kinds, since, until, detail, flow_id, cursor, limit }) => {
    try {
      const params: Record<string, string | number | undefined> = {
        recording, since, until, cursor, limit, flow_id,
        kinds: kinds && kinds.length > 0 ? kinds.join(",") : undefined,
        // Summaries by default: a page of full flows carries every body.
        detail: flow_id ? "full" : detail ?? "summary",
      };
      return answer(await apiRequest("GET", "/api/v1/recordings/events", params));
    } catch (e) {
      return failure(e);
    }
  });

  server.registerTool("get_recording_path", {
    description: `A recording's steps as one path that can be run again without an agent (#813): each action that changed the device, kept by what was asked for and what answered -- a tap_element by its selector and the element that matched, with the point and screen size as evidence -- not by where the finger went. Typed text, a URL with a secret in its query and a launch's environment are named (TEXT_1, URL_1, ENV_1), never given: the values stay in the recording's params.json on the server, readable only by its owner and never downloaded with the recording.

The path says what it lacks: "gaps" lists actions with no replay step (a gesture, a location, a permission) and spans the recording does not cover; "missing_values" lists steps whose value was not kept; "complete" is true only with neither, on a recording that stopped cleanly. Steps are recorded only while a recording with actions is running, so start_recording before the path you want to keep. Read quern://guide/logs/replay-paths for the format.`,
    inputSchema: strictParams({
      recording_id: z.string().describe("The recording's id, from start_recording or list_recordings"),
    }),
  }, async ({ recording_id }) => {
    try {
      if (!/^rec_[0-9a-f]{12}$/.test(recording_id)) {
        throw new Error(`${JSON.stringify(recording_id)} is not a recording id (rec_ and 12 hex digits, from start_recording or list_recordings)`);
      }
      return answer(await apiRequest("GET", `/api/v1/recordings/${encodeURIComponent(recording_id)}/path`));
    } catch (e) {
      return failure(e);
    }
  });

  server.registerTool("replay_path", {
    description: `Run a path from get_recording_path again on a device, with no agent (#813): each step through the same tool an agent would call, so a found bug can be run again as a test. Give recording_id (its path, with the values in its params.json), or path -- a path object as get_recording_path returned it -- with params or params_file for the values it names (TEXT_1, URL_1, ENV_1).

Before tapping anything it checks the path: a path that is not complete (gaps, a recording that never stopped) is refused (400 with what is missing) unless allow_gaps, which then lists each gap in gaps_passed where the replay passed it; a value the path names and the replay was not given is refused either way. Each element step first waits up to wait_s (default 10) for its element. A coordinate tap or swipe recorded on a different screen size is not moved: the replay stops there.

A path's check steps (written with add_check, or by hand) look instead of acting, and give the answer a verdict: "bug" when a bug check held, "fixed" when every bug check was read and none held, "inconclusive" when the replay stopped before one or one could not tell; checks lists each reading. A checkpoint (means "reached") that does not hold stops the replay as diverged. A path with a screen check needs its knowledge base loaded, and one with a flow check the proxy running, or it is refused before anything runs.

The answer: outcome "passed" or "diverged", results per step, and divergence at the first step that did not do what the recording saw -- why, the step's own answer, the screen (and which screen, with a knowledge base loaded), the app in front, what is now at the recorded element's point, and a screenshot, attached here as an image. The replay's actions are in the trace like any others. Can take minutes; abandoning the call stops it.`,
    inputSchema: strictParams({
      recording_id: z.string().optional().describe("Replay this recording's path, with its own kept values"),
      path: z.record(z.string(), z.unknown()).optional().describe("Or a path object, as get_recording_path returned it"),
      params: z.record(z.string(), z.string()).optional().describe("Values by name, such as {\"TEXT_1\": \"...\"}; with recording_id they replace the recording's own"),
      params_file: z.string().optional().describe("With path: an absolute path to a params.json on the server's Mac (owner only)"),
      udid: z.string().optional().describe("Device to replay on (default: the active device)"),
      allow_gaps: z.boolean().optional().describe("Run a path that is not complete, reporting each gap where it was passed"),
      wait_s: z.number().min(0).max(60).optional().describe("How long each step waits for its element to appear (default 10)"),
    }),
  }, async (args, extra) => {
    try {
      if (args.recording_id !== undefined && !/^rec_[0-9a-f]{12}$/.test(args.recording_id)) {
        throw new Error(`${JSON.stringify(args.recording_id)} is not a recording id (rec_ and 12 hex digits, from start_recording or list_recordings)`);
      }
      // No client-side limit: a long path takes as long as its steps do.
      // Cancelling the call closes the request, and the server stops the
      // replay when it sees its caller leave (CodeRabbit, #845).
      const result = await apiRequest("POST", "/api/v1/replays", undefined, args, "none",
                                      undefined, extra.signal) as {
        replay_id?: string; screenshot_url?: string | null;
      };
      const content: Array<{ type: "text"; text: string } | { type: "image"; data: string; mimeType: string }> = [
        { type: "text" as const, text: JSON.stringify(result, null, 2) },
      ];
      if (result?.replay_id && result.screenshot_url) {
        try {
          const srv = discoverServer();
          const url = new URL(`/api/v1/replays/${encodeURIComponent(result.replay_id)}/screenshot`, srv.url);
          const resp = await serverFetch(srv, url.toString(), { headers: quernHeaders(srv.apiKey) });
          if (resp.ok) {
            content.push({
              type: "image" as const,
              data: Buffer.from(await resp.arrayBuffer()).toString("base64"),
              mimeType: resp.headers.get("content-type") || "image/png",
            });
          } else {
            content.push({ type: "text" as const, text: `The divergence screenshot could not be fetched (${resp.status}).` });
          }
        } catch (e) {
          content.push({ type: "text" as const, text: `The divergence screenshot could not be fetched: ${errorText(e)}` });
        }
      }
      return { content };
    } catch (e) {
      return failure(e);
    }
  });

  server.registerTool("list_recordings", {
    description: "The recordings this server is making or has made since it started: device, who asked (requested_by), directory, state, counts, drops and gaps.",
    inputSchema: strictParams({
      requested_by: z.string().optional().describe("Only the recordings started with this requested_by"),
    }),
  }, async ({ requested_by }) => {
    try {
      return answer(await apiRequest("GET", "/api/v1/recordings", requested_by ? { requested_by } : undefined));
    } catch (e) {
      return failure(e);
    }
  });

  server.registerTool("download_recording", {
    description: "Copy a recording's files -- events.jsonl, manifest.json, video-N.mp4 -- from the quern server to a directory on this machine, for when the server is another machine (its paths are on its disk, not this one). A client key downloads only its own recordings. A recording still being made gives what has been written so far.",
    inputSchema: strictParams({
      recording_id: z.string().describe("The recording's id, from start_recording or list_recordings"),
      dest: z.string().optional().describe("Directory to write into, on this machine (default ./quern-recordings/<id>); made if missing"),
    }),
  }, async ({ recording_id, dest }) => {
    try {
      // The server's ids, and nothing else: the default dest is built from it,
      // and "../x" would have made a directory outside it (CodeRabbit).
      if (!/^rec_[0-9a-f]{12}$/.test(recording_id)) {
        throw new Error(`${JSON.stringify(recording_id)} is not a recording id (rec_ and 12 hex digits, from start_recording or list_recordings)`);
      }
      const id = encodeURIComponent(recording_id);
      const listing = await apiRequest("GET", `/api/v1/recordings/${id}/files`) as {
        live: boolean; files: { name: string; bytes: number }[];
      };
      const target = resolve(dest ?? join("quern-recordings", recording_id));
      await mkdir(target, { recursive: true });
      const srv = discoverServer();
      const written: { name: string; bytes: number }[] = [];
      for (const file of listing.files) {
        const resp = await serverFetch(srv, `${srv.url}/api/v1/recordings/${id}/files/${encodeURIComponent(file.name)}`,
          { headers: quernHeaders(srv.apiKey) }, { noTimeouts: true });
        if (!resp.ok || !resp.body) {
          throw new Error(`HTTP ${resp.status}: ${await resp.text()} (downloading ${file.name})`);
        }
        const out = join(target, basename(file.name));
        // Written aside and moved into place: a download cut off leaves no
        // half file under the real name (review).
        const part = `${out}.part`;
        try {
          await pipeline(Readable.fromWeb(resp.body as never), createWriteStream(part));
          // A connection closed early can read as the end of the file: the
          // length promised is what says it is whole (review, #482).
          const expected = Number(resp.headers.get("content-length") ?? NaN);
          const got = (await stat(part)).size;
          if (Number.isFinite(expected) && got !== expected) {
            throw new Error(`the server sent ${got} of ${expected} bytes of ${file.name}`);
          }
          await rename(part, out);
        } catch (e) {
          await rm(part, { force: true });
          throw e;
        }
        written.push({ name: file.name, bytes: (await stat(out)).size });
      }
      return answer({
        recording_id, dest: target, files: written,
        ...(listing.live ? { note: "still recording: these are the files as written so far" } : {}),
      });
    } catch (e) {
      return failure(e);
    }
  });
}
