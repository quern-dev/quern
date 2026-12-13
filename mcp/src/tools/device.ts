import { writeFile, mkdir } from "node:fs/promises";
import { dirname } from "node:path";
import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { discoverServer } from "../config.js";
import { apiRequest, quernHeaders, ServerRefused, serverFetch } from "../http.js";
import { mustUpload, type Uploaded, uploadApp } from "../remote-paths.js";
import { PLATFORM_DESCRIPTION, platformFields } from "../platform.js";
import { strictParams, errorText } from "./helpers.js";
import { elsewhereHint } from "./system.js";

export function registerDeviceTools(server: McpServer): void {
  server.registerTool("list_devices", {
    description: `List available iOS and Android devices (simulators, emulators, physical), plus tool availability (simctl, idb, devicectl, adb). Returns device UDIDs, names, models (what the hardware is, e.g. "iPhone 15 Pro", whatever the device is called), states, OS versions, and for Android devices ca_install (automatic: a rootable build, quern installs its CA; manual: not rootable -- your own app's debug build can trust quern's CA with nothing on the device, or a person installs a user certificate, for apps that trust them; unknown); the name filter matches names and models. On this project's platform by default (see platform). Does NOT change the active device. A filtered list that comes back empty may carry "elsewhere": paired servers that have matching devices, and the use_remote call to get there.`,
    inputSchema: strictParams({
      state: z
        .enum(["booted", "shutdown"])
        .optional()
        .describe("Filter by device state"),
      type: z
        .enum(["simulator", "device", "android_emulator", "android_device"])
        .optional()
        .describe("Filter by device type"),
      name: z
        .string()
        .optional()
        .describe("Filter by device name or model (case-insensitive, underscores as spaces, exact match preferred, substring fallback)"),
      os_version: z
        .string()
        .optional()
        .describe("Filter by OS version prefix (e.g. '18', '18.2', 'iOS 18.2', 'Android 16')"),
      platform: z.enum(["ios", "android"]).optional().describe(
        PLATFORM_DESCRIPTION.replace("is refused with the matches on each side", "lists both")),
      device_family: z
        .string()
        .optional()
        .describe("Filter by device family: 'iPhone', 'iPad', 'Apple Watch', 'Apple TV'"),
      cert_installed: z
        .coerce.boolean()
        .optional()
        .describe("Filter by mitmproxy CA certificate installation status (true = cert installed, false = not installed)"),
      include_disconnected: z
        .coerce.boolean()
        .optional()
        .default(false)
        .describe(
          "Include physical devices that are paired but not currently reachable. By default, only connected devices are shown."
        ),
    }),
  }, async ({ state, type, name, os_version, device_family, platform, cert_installed,
               include_disconnected }) => {
    const picking = platformFields(platform);
    try {
      const params: Record<string, string | number | boolean | undefined> = { ...picking };
      if (state) params.state = state;
      if (type) params.device_type = type;
      if (name) params.name = name;
      if (os_version) params.os_version = os_version;
      if (device_family) params.device_family = device_family;
      if (cert_installed !== undefined) params.cert_installed = cert_installed;
      if (include_disconnected) params.include_disconnected = true;

      const data = (await apiRequest("GET", "/api/v1/device/list", params)) as {
        devices: Array<Record<string, unknown>>;
        tools: Record<string, boolean>;
        active_udid: string | null;
        elsewhere?: string;
      };
      // Nothing here matches what was asked for: say where something does.
      // An agent that found no iOS 17.5 iPhone here told the user none
      // existed, and offered to download the runtime (found live).
      // Only filters the hint can check: state and cert_installed it cannot,
      // so a remote it named could list nothing (CodeRabbit).
      if (Array.isArray(data?.devices) && !data.devices.length &&
          (name || os_version || device_family || type) &&
          state === undefined && cert_installed === undefined) {
        const hint = await elsewhereHint({
          name, os_version, device_family, device_type: type, listing: true,
          ...picking,
        }, "None here", "list_devices");
        if (hint) data.elsewhere = hint.trim();
      }

      return {
        content: [
          {
            type: "text" as const,
            text: JSON.stringify(data, null, 2),
          },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("boot_device", {
    description: `Boot an iOS simulator or Android emulator by UDID or name. Not supported for physical devices. For a simulator it returns once the boot has finished and its screen can be read -- iOS keeps SpringBoard starting for some seconds after it reports booted, and reads and taps fail meanwhile. screen_ready says whether it got there (screen_ready_after_s, how long it took); false, with screen_ready_error, means the simulator booted but its screen could not be read within a minute, so taps and reads may fail until it can.`,
    inputSchema: strictParams({
      udid: z.string().optional().describe("Device UDID to boot"),
      name: z
        .string()
        .optional()
        .describe('Device name to boot (e.g. "iPhone 16 Pro")'),
    }),
  }, async ({ udid, name }) => {
    try {
      const body: Record<string, unknown> = {};
      if (udid) body.udid = udid;
      if (name) body.name = name;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/boot",
        undefined,
        body
      );

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("shutdown_device", {
    description: `Shutdown an iOS simulator or Android emulator. Not supported for physical devices.`,
    inputSchema: strictParams({
      udid: z.string().describe("Device UDID to shutdown"),
    }),
  }, async ({ udid }) => {
    try {
      const data = await apiRequest(
        "POST",
        "/api/v1/device/shutdown",
        undefined,
        { udid }
      );

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("erase_device", {
    description: `Erase a simulator or Android emulator, resetting it to factory state. All apps, data, and settings are removed. A simulator is shut down first and left shut down. An Android emulator is killed and booted again with -wipe-data, so it comes back running, cold-booted, and possibly on a different serial — use the udid in the response, which also carries restarted: true (and previous_udid if the serial changed). A shut-down AVD (avd:NAME) is booted with -wipe-data and comes back running. The call returns once Android has finished starting, which can take a few minutes. If it fails after the emulator was shut down, the error says so: the emulator is gone and may already be wiped. Not supported for physical iOS or Android devices, or for an emulator attached over TCP.`,
    inputSchema: strictParams({
      udid: z.string().describe("Simulator UDID, Android emulator serial (emulator-NNNN), or a shut-down AVD as avd:NAME"),
    }),
  }, async ({ udid }) => {
    try {
      const data = await apiRequest(
        "POST",
        "/api/v1/device/erase",
        undefined,
        { udid }
      );

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("install_app", {
    description: `Install an app (.app, .ipa, or .apk) on an iOS or Android device. app_path is on the machine this MCP runs on: when the quern server is on another machine, or this MCP uses a client key, the app is sent to the server first (a .app bundle as a gzipped tar), and the answer carries what was uploaded.`,
    inputSchema: strictParams({
      app_path: z.string().describe("Path to the .app, .ipa, or .apk file, on this machine"),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ app_path, udid }) => {
    try {
      const body: Record<string, unknown> = {};
      if (udid) body.udid = udid;
      // Sent, not named, when the server's disk is not this one or the key
      // may not name server paths (#254, phase 3b).
      const target = discoverServer();
      let uploaded: Uploaded | undefined;
      if (await mustUpload(target)) {
        uploaded = await uploadApp(target, app_path);
        body.upload_id = uploaded.upload_id;
      } else {
        body.app_path = app_path;
      }

      const data = await apiRequest(
        "POST",
        "/api/v1/device/app/install",
        undefined,
        body
      );
      const answer = uploaded
        ? { ...(data as object), uploaded: { name: uploaded.name, bytes: uploaded.bytes } }
        : data;

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(answer, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("launch_app", {
    description: `Launch an app by bundle ID (iOS) or package name (Android) on any device.

On a simulator the answer carries front_confirmed: true when a screen read showed the app in front, false (with a warning) when it is running but reads still showed another app after 3 s, so the screen may still be the previous one, and null when quern could not tell. When it is not true, wait_for_element for one of the app's elements before acting on the screen.

NOTE: If you want to capture network traffic from this app:
1. Ensure the proxy is running (start_proxy)
2. Enable system proxy (configure_system_proxy)
3. Launch the app (this tool)
4. When done, disable system proxy (unconfigure_system_proxy)`,
    inputSchema: strictParams({
      bundle_id: z.string().describe("App bundle ID (iOS) or package name (Android), e.g. com.example.MyApp"),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
      env: z
        .record(z.string(), z.string())
        .optional()
        .describe("Environment variables for the app process, on an iOS simulator (simctl's SIMCTL_CHILD_ convention) or a physical iPhone (through WDA, or devicectl when it is driven over CoreDevice, where restarted is always null). Variables reach only a process that is starting, so with a non-empty env a running app is restarted; the response says so (restarted: true/false, or null when quern could not tell) and confirms env_applied. QUERN_AUTOMATION=YES is set whenever quern starts the app, unless env sets it. On a physical iPhone the launch is confirmed by the app reaching the foreground; launch_confirmed is null, with launch_check_error, when that could not be read. Android apps take no environment variables: env_applied is false there, with a warning. Names must be non-empty and contain no '=' or NUL."),
      include_screen_context: z
        .boolean()
        .default(false)
        .describe("Include a screen summary in the response after the app launches. Waits 0.5s for the screen to settle. With landmarks loaded it also tries to identify the screen you landed on, so you do not need a follow-up get_screen_summary?identify=true: confidence is 'exact', 'ambiguous' (candidates lists them) or 'none', and identified_as is null when nothing matched. Nothing is added when no landmarks are loaded. The summary carries \"backend\", naming which of quern's UI backends read the screen ('sim-bridge' or 'idb' on a simulator, 'wda' or 'coredevice' on a physical iPhone, 'u2' on Android) -- worth checking if the screen you landed on is not the one you expected. A summary that could not be read within 25 s, or at all, comes back as an error field saying why; the action itself was still done."),
      capture_screenshots: z
        .boolean()
        .default(false)
        .describe("Capture before/after screenshots around the app launch."),
      settle_delay: z
        .coerce.number()
        .min(0)
        .max(10)
        .optional()
        .describe("Seconds to wait before capturing after screenshot/screen context (default 1.0)."),
    }),
  }, async ({ bundle_id, udid, env, include_screen_context, capture_screenshots, settle_delay }) => {
    try {
      const body: Record<string, unknown> = { bundle_id };
      if (udid) body.udid = udid;
      if (env) body.env = env;
      if (include_screen_context) body.include_screen_context = true;
      if (capture_screenshots) body.capture_screenshots = true;
      if (settle_delay !== undefined) body.settle_delay = settle_delay;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/app/launch",
        undefined,
        body
      );

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("terminate_app", {
    description: `Terminate a running app by bundle ID (iOS) or package name (Android). Stopping an app that is not running is not an error: status is "not_running" and was_running is false. was_running is null when the platform cannot tell (Android force-stop, or a physical iPhone whose WDA could not confirm). An app that is not installed is refused with 400, so a mistyped bundle id never reads as a clean stop.`,
    inputSchema: strictParams({
      bundle_id: z.string().describe("App bundle ID or package name"),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ bundle_id, udid }) => {
    try {
      const body: Record<string, unknown> = { bundle_id };
      if (udid) body.udid = udid;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/app/terminate",
        undefined,
        body
      );

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("uninstall_app", {
    description: `Uninstall an app from an iOS or Android device by bundle ID or package name.`,
    inputSchema: strictParams({
      bundle_id: z.string().describe("App bundle ID or package name"),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ bundle_id, udid }) => {
    try {
      const body: Record<string, unknown> = { bundle_id };
      if (udid) body.udid = udid;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/app/uninstall",
        undefined,
        body
      );

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("list_apps", {
    description: `List installed apps on an iOS or Android device.`,
    inputSchema: strictParams({
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ udid }) => {
    try {
      const data = await apiRequest("GET", "/api/v1/device/app/list", {
        udid,
      });

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("get_performance", {
    description: `CPU, memory and thread count of one running app, measured over a short sample. Works on iOS simulators, physical iOS devices and Android.

cpu_percent is percent of one core, so a busy multi-threaded app can read above 100. memory_bytes is what memory_kind says: phys_footprint on iOS (the number Xcode shows) or pss on Android (Android Studio's).

Android also returns frames from gfxinfo: total frames, janky frames and frame-time percentiles, counted since the app started. Compare two calls to see what one interaction rendered. janky_method says which jank count it is: Android 12+ prints a deadline-based count and a legacy fixed-threshold one, which can read several times higher on an emulator, so the deadline count is reported when it exists.

Physical iOS devices also return display_fps: Core Animation frames per second for the whole display, not just this app, read once just after the CPU sample. It is 0 when nothing on screen is moving.

sample_seconds in the answer is the window CPU was actually measured over, timed on the device where it can be.

A metric that could not be read is null and named in unavailable with the reason. A null is never a zero. running: false means quern asked and the app is not running; when quern cannot ask, it returns an error instead.`,
    inputSchema: strictParams({
      bundle_id: z
        .string()
        .min(1)
        .describe("Bundle id (iOS) or package name (Android) of the app"),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
      sample_seconds: z
        .number()
        .min(0.2)
        .max(5)
        .optional()
        .describe("How long to measure CPU over, in seconds (default 1)"),
    }),
  }, async ({ bundle_id, udid, sample_seconds }) => {
    try {
      const data = await apiRequest("GET", "/api/v1/device/app/performance", {
        bundle_id,
        udid,
        sample_seconds,
      });

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("get_thread_stacks", {
    description: `What one running app's threads are doing right now: the main thread's stack, innermost frame first, symbolicated. Use it while an app is hung or slow to see where the main thread is stuck.

iOS simulators: macOS sample reads the app for about a second. Each thread's frames are the path it was on most, and samples_on_stack of samples says how often: a hung thread is on one path in every sample, a busy one splits its time.

Physical iOS devices: one stackshot, an instant of every thread. The app's own frames are symbolicated from its dSYM, found by UUID with the same lookup crash symbolication uses (a build quern made, or one Spotlight indexed). The OS's frames come from the symbols Xcode copies off the device the first time it is used for development. symbols says per image how far that got and why not, and counts the frames that could not be placed, with the reason. A stackshot needs the device's kernel profiler, so it fails while an Instruments or xctrace recording, or a quern profile, holds it.

Android: not supported without root, and unavailable says so. A hang's main-thread gap is in a profile (start_profile, hangs preset).

all_threads returns every thread, the main one first; thread_count is how many there are either way. A stack deeper than max_frames keeps its innermost frames, and frames_cut says how many were dropped. running: false means the app is not running.`,
    inputSchema: strictParams({
      bundle_id: z
        .string()
        .min(1)
        .describe("Bundle id (iOS) or package name (Android) of the app"),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
      all_threads: z
        .boolean()
        .optional()
        .describe("Every thread, not just the main one (default false)"),
      max_frames: z
        .number()
        .int()
        .min(1)
        .max(128)
        .optional()
        .describe("Frames kept per thread, innermost first (default 40)"),
    }),
  }, async ({ bundle_id, udid, all_threads, max_frames }) => {
    try {
      const data = await apiRequest("GET", "/api/v1/device/app/thread-stacks", {
        bundle_id,
        udid,
        all_threads,
        max_frames,
      });

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("get_device_condition", {
    description: `The induced condition a physical iPhone is in, as the device itself reports it, and every condition it offers: Network Link profiles (100% loss, 3G, Edge, LTE, high-latency DNS...), thermal states and GPU performance states.

active is null when none is. A condition quern set says set_by: "quern" with set_at; one set some other way, such as Xcode's Devices window, says set_by: "other". list_devices shows the ones quern set without asking the device.

Physical iPhones only: simulators and Android have no such channel.`,
    inputSchema: strictParams({
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ udid }) => {
    try {
      const data = await apiRequest("GET", "/api/v1/device/condition", { udid });
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return { content: [{ type: "text" as const, text: errorText(e) }], isError: true };
    }
  });

  server.registerTool("set_device_condition", {
    description: `Put a physical iPhone in an induced condition, such as a slow or lossy network, to see how an app copes. It changes the whole phone, not one app, and only one condition is active at a time: setting one clears the last first, and replaced says what that was.

profile is one of the identifiers get_device_condition lists, such as SlowNetwork3G, SlowNetworkEdgeBad, SlowNetwork100PctLoss or SlowNetworkHighLatencyDNS. Thermal and GPU states (ThermalFair, ThermalSerious, GPUPerformanceStateMin...) change how the whole phone performs, so they need allow_performance: true.

The answer is the condition as the device reports it active, not as asked for. Quern undoes what it set: when you call clear_device_condition, when the hold that set it ends (release_devices, or the session expiring), and when the server stops. One quern held ends with it if the server dies -- a network condition at once, a thermal state soon after (still on 3 s after a kill -9 in one test) -- and the next start clears any left. Until then the phone stays in it, so clear it when done. 100% packet loss can cut the phone off from quern itself if it is reached over the network rather than USB.`,
    inputSchema: strictParams({
      profile: z
        .string()
        .min(1)
        .describe("The condition to set, as get_device_condition lists it: e.g. SlowNetwork3G"),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
      allow_performance: z
        .boolean()
        .optional()
        .describe("Allow a thermal or GPU state, which slows the whole phone (default false)"),
    }),
  }, async ({ profile, udid, allow_performance }) => {
    try {
      const data = await apiRequest("POST", "/api/v1/device/condition", undefined, {
        profile,
        udid,
        allow_performance,
      });
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return { content: [{ type: "text" as const, text: errorText(e) }], isError: true };
    }
  });

  server.registerTool("clear_device_condition", {
    description: `Clear a physical iPhone's induced condition, whoever set it, and wait until the device reports none active. cleared is what was active, null when nothing was.`,
    inputSchema: strictParams({
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ udid }) => {
    try {
      const data = await apiRequest("DELETE", "/api/v1/device/condition", { udid });
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return { content: [{ type: "text" as const, text: errorText(e) }], isError: true };
    }
  });

  server.registerTool("take_screenshot", {
    description: `Capture a screenshot from a simulator or physical device. Returns the image as base64-encoded data, or saves to disk when save_path is provided.`,
    inputSchema: strictParams({
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
      format: z
        .enum(["png", "jpeg"])
        .default("png")
        .describe("Image format"),
      scale: z
        .coerce.number()
        .min(0.1)
        .max(1.0)
        .default(0.5)
        .describe("Scale factor (0.1-1.0, default 0.5)"),
      quality: z
        .coerce.number()
        .min(1)
        .max(100)
        .default(85)
        .describe("JPEG quality (1-100, ignored for PNG)"),
      save_path: z
        .string()
        .optional()
        .describe(
          "Save screenshot to this file path instead of returning base64. Parent directories are created automatically."
        ),
    }),
  }, async ({ udid, format, scale, quality, save_path }) => {
    try {
      const srv = discoverServer();
      const url = new URL("/api/v1/device/screenshot", srv.url);
      if (udid) url.searchParams.set("udid", udid);
      url.searchParams.set("format", format);
      url.searchParams.set("scale", String(scale));
      url.searchParams.set("quality", String(quality));

      const resp = await serverFetch(srv, url.toString(), {
        headers: quernHeaders(srv.apiKey),
      });

      if (!resp.ok) {
        const text = await resp.text();
        throw new ServerRefused(resp.status, text);
      }

      const buffer = Buffer.from(await resp.arrayBuffer());

      if (save_path) {
        await mkdir(dirname(save_path), { recursive: true });
        await writeFile(save_path, buffer);
        return {
          content: [
            {
              type: "text" as const,
              text: `Screenshot saved to ${save_path}`,
            },
          ],
        };
      }

      return {
        content: [
          {
            type: "image" as const,
            data: buffer.toString("base64"),
            mimeType:
              resp.headers.get("content-type") || "image/png",
          },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("take_annotated_screenshot", {
    description: `Capture a screenshot with accessibility annotations overlaid. Draws red bounding boxes and labels on interactive UI elements. When no interactive elements are found, automatically overlays a coordinate grid (in points, matching the tap coordinate system) so you can identify tap positions visually. Use grid=true to force the grid even when elements exist, or grid=<number> for custom point spacing.`,
    inputSchema: strictParams({
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
      scale: z
        .coerce.number()
        .min(0.1)
        .max(1.0)
        .default(0.5)
        .describe("Scale factor (0.1-1.0, default 0.5)"),
      quality: z
        .coerce.number()
        .min(1)
        .max(100)
        .default(85)
        .describe("JPEG quality (1-100, used for base screenshot before annotation)"),
      grid: z
        .union([z.literal(true), z.coerce.number().int().min(0)])
        .optional()
        .describe(
          "Coordinate grid overlay. true = 50pt grid, number = custom spacing in points, 0 = disable auto-grid. Omit for auto (grid when no interactive elements found)."
        ),
      save_path: z
        .string()
        .optional()
        .describe(
          "Save screenshot to this file path instead of returning base64. Parent directories are created automatically."
        ),
    }),
  }, async ({ udid, scale, quality, grid, save_path }) => {
    try {
      const srv = discoverServer();
      const url = new URL("/api/v1/device/screenshot/annotated", srv.url);
      if (udid) url.searchParams.set("udid", udid);
      url.searchParams.set("scale", String(scale));
      url.searchParams.set("quality", String(quality));
      if (grid !== undefined) {
        const gridVal = grid === true ? 50 : grid;
        url.searchParams.set("grid", String(gridVal));
      }

      const resp = await serverFetch(srv, url.toString(), {
        headers: quernHeaders(srv.apiKey),
      });

      if (!resp.ok) {
        const text = await resp.text();
        throw new ServerRefused(resp.status, text);
      }

      const buffer = Buffer.from(await resp.arrayBuffer());

      if (save_path) {
        await mkdir(dirname(save_path), { recursive: true });
        await writeFile(save_path, buffer);
        return {
          content: [
            {
              type: "text" as const,
              text: `Annotated screenshot saved to ${save_path}`,
            },
          ],
        };
      }

      return {
        content: [
          {
            type: "image" as const,
            data: buffer.toString("base64"),
            mimeType: "image/png",
          },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("start_screenshot_timeline", {
    description: `Start a screenshot timeline that auto-captures a screenshot after every UI action (tap, type, swipe, launch, open_url, etc.). Screenshots are saved sequentially with high-fidelity action labels. Call stop_screenshot_timeline to get the manifest with all entries.

Use this to build visual test reports — every action becomes a timestamped step with a screenshot.`,
    inputSchema: strictParams({
      udid: z.string().optional().describe("Device UDID for screenshots (defaults to active device)"),
      session_id: z.string().optional().describe("Custom session ID (auto-generated if omitted)"),
    }),
  }, async ({ udid, session_id }) => {
    try {
      const body: Record<string, unknown> = {};
      if (udid) body.udid = udid;
      if (session_id) body.session_id = session_id;
      const data = await apiRequest("POST", "/api/v1/device/screenshot/timeline/start", undefined, body);
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("stop_screenshot_timeline", {
    description: `Stop the active screenshot timeline and return its manifest. The manifest lists every action with timestamp, action label, screenshot path, and HTTP status code.`,
    inputSchema: strictParams({}),
  }, async () => {
    try {
      const data = await apiRequest("POST", "/api/v1/device/screenshot/timeline/stop");
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("get_screenshot_timeline", {
    description: `Get the manifest of the active screenshot timeline without stopping it. Shows all entries captured so far.`,
    inputSchema: strictParams({}),
  }, async () => {
    try {
      const data = await apiRequest("GET", "/api/v1/device/screenshot/timeline");
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("set_location", {
    description: `Set the simulated GPS location on an iOS simulator or Android emulator.`,
    inputSchema: strictParams({
      latitude: z.coerce.number().describe("GPS latitude"),
      longitude: z.coerce.number().describe("GPS longitude"),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ latitude, longitude, udid }) => {
    try {
      const body: Record<string, unknown> = { latitude, longitude };
      if (udid) body.udid = udid;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/location",
        undefined,
        body
      );

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("open_url", {
    description: `Open a URL on a simulator, emulator, or physical iPhone using the platform's default handler. Supports any URI scheme the device has a handler for: https://, geo: (maps), tel:, mailto:, custom app URL schemes, deep links, universal links, and settings URIs (Android: android.settings.* actions, iOS: App-prefs:).

Note: tel: and mailto: are unavailable on iOS simulators (no Phone or Mail app).

On a physical iPhone on iOS 27+ where WebDriverAgent cannot run (no Xcode, or none built), the URL is handed to an app rather than routed by the system: to bundle_id when given (route "app", and opened_in_app says whether it stayed there), else an http(s) URL to Safari (route "safari", where a universal link is not passed on to its app). Any other scheme then needs bundle_id.

Examples:
- Web: "https://example.com"
- Maps: "geo:48.8584,2.2945?z=15" (Android) or "maps://?ll=48.8584,2.2945&z=15" (iOS)
- Settings: "App-prefs:WIFI" (iOS) — Android uses action-based intents via adb
- Deep link: "myapp://path/to/screen"

Deep links open the way a tapped link does, on every platform -- except an iPhone where WebDriverAgent cannot run, above: through the system's own routing, so an https link reaches the app only if the domain says it may -- apple-app-site-association on iOS (simctl openurl on a simulator, whichever UI backend is reading it; WDA's /url on a physical iPhone, iOS 16.4+), assetlinks.json App Links on Android (a VIEW intent with no package, carrying the BROWSABLE category a browser tap does for an http(s) link; other schemes go without it, as before). That is the route that tests what a user gets.

direct=true (Android only) delivers the intent to bundle_id instead, bypassing App Links verification the way the app's Espresso tests do. Use it for staging and other debug builds, whose links are not verified App Links and would otherwise open in the browser. iOS refuses direct: it has no route that keeps universal-link routing.

bundle_id names the app the link should open in, and quern reports whether it did: opened_in_app true/false with foreground_app (a bundle id or package on a device, the display name on a simulator) and on Android foreground_activity, plus a warning when it went elsewhere -- the browser, or Android's app chooser (more than one activity claims the URL). On Android, crashed says whether the app crashed after the open, read from the crash buffer, because a crash can leave the app's own previous screen in front and look like success. opened_in_app and crashed are null, with opened_in_app_error or crash_check_error, when quern could not tell. A sighting counts only 2s after the open, so a confirmed open takes at least that long. 'via' names the transport (simctl, wda, adb, or coredevice on an iPhone without WDA) and 'route' the routing (system, direct, or without WDA app or safari).`,
    inputSchema: strictParams({
      url: z.string().describe(
        "URL or URI to open (e.g. https://example.com, geo:48.8,2.3?z=15, maps://?ll=48.8,2.3)"
      ),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
      bundle_id: z
        .string()
        .optional()
        .describe("The app the link should open in. quern waits up to 5s for it to come to the front (10s on an iPhone without WDA) and reports opened_in_app. It does not change how the URL is delivered unless direct=true -- except on an iPhone on iOS 27+ where WDA cannot run, where the URL is handed to this app, and without it an http(s) URL goes to Safari and any other scheme is refused."),
      direct: z
        .boolean()
        .optional()
        .describe("Android only: deliver the intent to bundle_id instead of the system's routing, bypassing App Links verification (as Espresso does). Needed for staging/debug builds, whose links are not verified App Links. Requires bundle_id; refused on iOS."),
      include_screen_context: z
        .boolean()
        .default(false)
        .describe("Include a screen summary in the response after the URL is handled. Waits 0.5s for the screen to settle. With landmarks loaded it also tries to identify the screen you landed on, so you do not need a follow-up get_screen_summary?identify=true: confidence is 'exact', 'ambiguous' (candidates lists them) or 'none', and identified_as is null when nothing matched. Nothing is added when no landmarks are loaded. The summary carries \"backend\", naming which of quern's UI backends read the screen ('sim-bridge' or 'idb' on a simulator, 'wda' or 'coredevice' on a physical iPhone, 'u2' on Android) -- worth checking if the screen you landed on is not the one you expected. A summary that could not be read within 25 s, or at all, comes back as an error field saying why; the action itself was still done."),
      capture_screenshots: z
        .boolean()
        .default(false)
        .describe("Capture before/after screenshots around the URL open."),
      settle_delay: z
        .coerce.number()
        .min(0)
        .max(10)
        .optional()
        .describe("Seconds to wait before capturing after screenshot/screen context (default 1.0)."),
    }),
  }, async ({ url, udid, bundle_id, direct, include_screen_context, capture_screenshots, settle_delay }) => {
    try {
      const body: Record<string, unknown> = { url };
      if (udid) body.udid = udid;
      if (bundle_id) body.bundle_id = bundle_id;
      if (direct) body.direct = true;
      if (include_screen_context) body.include_screen_context = true;
      if (capture_screenshots) body.capture_screenshots = true;
      if (settle_delay !== undefined) body.settle_delay = settle_delay;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/open-url",
        undefined,
        body
      );

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("grant_permission", {
    description: `Grant an app permission on an iOS simulator or Android device (emulator or physical). iOS permissions: photos, camera, location, contacts, calendar, microphone, notifications. Android also supports: storage, phone, sms, call-log, body-sensors, nearby-devices, or any full android.permission.* string.`,
    inputSchema: strictParams({
      bundle_id: z.string().describe("App bundle identifier"),
      permission: z
        .string()
        .describe(
          "Permission to grant (photos, camera, location, contacts, calendar, microphone, notifications, etc.)"
        ),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ bundle_id, permission, udid }) => {
    try {
      const body: Record<string, unknown> = { bundle_id, permission };
      if (udid) body.udid = udid;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/permission",
        undefined,
        body
      );

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("set_locale", {
    description: `Set the system locale/language. Android: changes take effect immediately (API ≤ 32) or via setprop (rootable API 33+). iOS physical: changes language and locale via USB (device will briefly restart SpringBoard). iOS simulators (booted): the preferred language and region are set at once, and apps see them once relaunched (terminate_app, then launch_app); the home screen keeps its language until the simulator restarts. A simulator's answer says what the languages and region were before, so they can be put back.`,
    inputSchema: strictParams({
      lang: z.string().describe("Language code (e.g. 'en', 'ja', 'fr', 'de')"),
      country: z.string().optional().describe("Country code (e.g. 'US', 'JP', 'FR', 'DE')"),
      udid: z.string().optional().describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ lang, country, udid }) => {
    try {
      const body: Record<string, unknown> = { lang };
      if (country) body.country = country;
      if (udid) body.udid = udid;

      const data = await apiRequest("POST", "/api/v1/device/locale", undefined, body);
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("set_hardware_keyboard", {
    description: `Attach or detach the simulated hardware keyboard on an iOS simulator — the same switch as the simulator window's "Connect Hardware Keyboard" (shift-cmd-K) toggle — in Device Hub on Xcode 27, which replaced Simulator.app, and in Simulator.app before it. enabled=true hides the software keyboard (smaller UI trees, unobstructed screenshots during form filling); enabled=false restores the software keyboard for focused text fields. NOTE: type_text flips the simulator into hardware-keyboard mode as a side effect of sending key events — call this with enabled=false afterward if a later step expects the software keyboard to be visible.`,
    inputSchema: strictParams({
      enabled: z.boolean().describe("true = attach hardware keyboard (software keyboard hidden), false = detach (software keyboard shows for focused fields)"),
      udid: z.string().optional().describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ enabled, udid }) => {
    try {
      const body: Record<string, unknown> = { enabled };
      if (udid) body.udid = udid;

      const data = await apiRequest("POST", "/api/v1/device/keyboard", undefined, body);
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("get_simulator_settings", {
    description: `Read the iOS simulator settings quern can change with set_simulator_setting -- password_autofill, auto_correction, auto_capitalization, smart_punctuation, period_shortcut, predictive_text, spell_check -- and whether each is on or off ("mixed" when the keys it covers disagree, which set_simulator_setting rewrites; null when its file could not be read). Each entry says which runtimes it was verified on and whether that includes this simulator's (verified_here): the storage is undocumented, so an unverified runtime is reported rather than assumed.`,
    inputSchema: strictParams({
      udid: z.string().optional().describe("Target simulator UDID (defaults to active device)"),
    }),
  }, async ({ udid }) => {
    try {
      const data = await apiRequest("GET", "/api/v1/device/settings", udid ? { udid } : undefined);
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("set_simulator_setting", {
    description: `Turn an iOS simulator setting on or off without driving the Settings app. The ones that break automation: password_autofill (iOS's "Save Password?" sheet after a sign-in, invisible in the app's UI tree), auto_correction ("qft" becoming "qty"), auto_capitalization ("qft" becoming "Qft"), smart_punctuation (curly quotes, dashes), period_shortcut (double space becoming ". "), predictive_text, spell_check. Turning the text ones off is how to make type_text's exact read-back hold in fields iOS would otherwise rewrite.

Applying a change needs the simulator rebooted, which ENDS THE RUNNING APP. On a booted simulator the call therefore refuses with an error unless reboot=true -- so call it before launching the app under test, not in the middle of a test. A setting already in place, or a shut-down simulator, needs no reboot. The response says changed and rebooted, and carries a warning when this runtime is not one the setting was verified on. The change lasts until the simulator is erased.`,
    inputSchema: strictParams({
      name: z.enum(["password_autofill", "auto_correction", "auto_capitalization", "smart_punctuation", "period_shortcut", "predictive_text", "spell_check"]).describe("Which setting"),
      value: z.enum(["on", "off"]).describe("The state to set"),
      reboot: z.boolean().default(false).describe("Allow rebooting a booted simulator to apply the change. A reboot ends the running app."),
      udid: z.string().optional().describe("Target simulator UDID (defaults to active device)"),
    }),
  }, async ({ name, value, reboot, udid }) => {
    try {
      const body: Record<string, unknown> = { name, value, reboot };
      if (udid) body.udid = udid;
      const data = await apiRequest("POST", "/api/v1/device/settings", undefined, body);
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("set_simulator_appearance", {
    description: `Set a booted iOS simulator's appearance the way a user's phone might be set up: dark mode, the text size (Dynamic Type, up to the largest accessibility size), Increase Contrast and Reduce Motion. These are what find layout bugs nothing else does -- cut-off labels and buttons pushed off screen at large text sizes, unreadable colours in dark mode. Pass only what to change; the rest is left as it is.

appearance, text_size and increase_contrast reach a running app at once, with no relaunch. reduce_motion reaches apps launched after it: the answer's relaunch_needed names it, and relaunching the app (terminate_app, then launch_app) shows it. Every value lasts until the simulator is erased, and quern does not put it back on its own: the answer's changed field says what each one was before, and "default" restores a new simulator's value (light, large, off, off). Each value is read back after it is set, so the answer reports what the simulator now says. For the language and region use set_locale. Android: set_font_scale.`,
    inputSchema: strictParams({
      appearance: z.enum(["light", "dark", "default"]).optional().describe("Light or dark mode"),
      text_size: z.enum(["extra-small", "small", "medium", "large", "extra-large", "extra-extra-large", "extra-extra-extra-large", "accessibility-medium", "accessibility-large", "accessibility-extra-large", "accessibility-extra-extra-large", "accessibility-extra-extra-extra-large", "default"]).optional().describe("Dynamic Type size; large is iOS's default, the accessibility- sizes are the larger ones under Accessibility > Display & Text Size"),
      increase_contrast: z.enum(["on", "off", "default"]).optional().describe("Accessibility > Display & Text Size > Increase Contrast"),
      reduce_motion: z.enum(["on", "off", "default"]).optional().describe("Accessibility > Motion > Reduce Motion; reaches apps launched after it"),
      udid: z.string().optional().describe("Target simulator UDID (defaults to active device)"),
    }),
  }, async ({ appearance, text_size, increase_contrast, reduce_motion, udid }) => {
    try {
      const body: Record<string, unknown> = {};
      if (appearance !== undefined) body.appearance = appearance;
      if (text_size !== undefined) body.text_size = text_size;
      if (increase_contrast !== undefined) body.increase_contrast = increase_contrast;
      if (reduce_motion !== undefined) body.reduce_motion = reduce_motion;
      if (udid) body.udid = udid;
      const data = await apiRequest("POST", "/api/v1/device/appearance", undefined, body);
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("set_font_scale", {
    description: `Set the font scale on an Android device or emulator. Takes effect immediately. Standard values: 0.85 (small), 1.0 (default), 1.15 (large), 1.30 (largest). Any float value is accepted.`,
    inputSchema: strictParams({
      scale: z.coerce.number().describe("Font scale factor (1.0 = default)"),
      udid: z.string().optional().describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ scale, udid }) => {
    try {
      const body: Record<string, unknown> = { scale };
      if (udid) body.udid = udid;

      const data = await apiRequest("POST", "/api/v1/device/font-scale", undefined, body);
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("set_display_density", {
    description: `Set the display density (DPI) on an Android device or emulator. Takes effect immediately. Common values: 160 (mdpi), 240 (hdpi), 320 (xhdpi), 480 (xxhdpi). Omit dpi to reset to the device's physical default.`,
    inputSchema: strictParams({
      dpi: z.coerce.number().optional().describe("Display density in DPI. Omit to reset to default."),
      udid: z.string().optional().describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ dpi, udid }) => {
    try {
      const body: Record<string, unknown> = {};
      if (dpi !== undefined) body.dpi = dpi;
      if (udid) body.udid = udid;

      const data = await apiRequest("POST", "/api/v1/device/display-density", undefined, body);
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("preview_device", {
    description: `Open a live preview window showing a device's screen in real time. iOS physical devices use CoreMediaIO over USB. Booted iOS simulators are supported too, by a different route: quern-media reads the simulator framebuffer and serves it as MJPEG. Android devices (emulators and physical) use scrcpy (requires 'brew install scrcpy'). Multiple devices can be previewed independently. If no UDID is provided, opens preview windows for all connected USB iOS devices -- simulators are not included in that sweep and must be named. An iOS response that concerns one device carries a "kind" field, either 'device' or 'simulator', because a phone and a simulator of the same model report the same name. stop_preview returns it when given a UDID; without one it stops everything and returns an aggregate status with no kind. A UDID that is already being previewed returns status 'already_active' instead of 'added', with its original started_at: the existing window and stream are reused, not restarted. To restart one, call stop_preview for it first. A simulator answer also carries on_air, and off_air_reason while its window shows OFF AIR, so a reused preview that is reattaching or restarting is not mistaken for a live one.`,
    inputSchema: strictParams({
      udid: z
        .string()
        .optional()
        .describe(
          "UDID of a physical device (iOS or Android), a booted iOS simulator, or an Android emulator. If omitted, previews every USB-connected physical iOS device and nothing else -- no simulators, no Android."
        ),
    }),
  }, async ({ udid }) => {
    try {
      const body: Record<string, unknown> = {};
      if (udid) body.udid = udid;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/preview/start",
        undefined,
        body
      );

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("stop_preview", {
    description: `Stop a live device preview. Accepts the UDID of a physical device or of a booted simulator. If a UDID is provided, stops only that device's preview (others stay running). If no UDID is provided, stops all previews and terminates the preview process.`,
    inputSchema: strictParams({
      udid: z
        .string()
        .optional()
        .describe(
          "UDID of a specific device to stop previewing. If omitted, stops all previews."
        ),
    }),
  }, async ({ udid }) => {
    try {
      const body: Record<string, unknown> = {};
      if (udid) body.udid = udid;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/preview/stop",
        undefined,
        body
      );

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });

  server.registerTool("preview_status", {
    description: `Check the status of live device previews. Shows which devices are actively previewing, what can be previewed, and process state. ios.available lists booted iOS simulators always, and USB iOS devices once the preview process is running (status 'running'), each with a kind ('device' or 'simulator'). A simulator's id is its UDID, which preview_device takes. A device's id is a CoreMediaIO id, which preview_device does not take: preview a phone by the UDID list_devices reports. ios.simulators_error, when present, means simulators could not be listed, which is not the same as none being booted. ios.quern_media_built says whether the simulator preview engine has been built; when false, the first simulator preview builds it first and takes longer. When true, a preview can still rebuild it if its sources are newer, as after an update. A simulator preview carries on_air, and off_air_reason while its window shows OFF AIR.`,
    inputSchema: strictParams({}),
  }, async () => {
    try {
      const data = await apiRequest("GET", "/api/v1/device/preview/status");

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e),
          },
        ],
        isError: true,
      };
    }
  });
}
