import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { discoverServer } from "../config.js";
import { apiRequest } from "../http.js";
import { forgetCapture, recordCapture, recordDeviceProxy } from "../carried.js";
// As mocks: never in the middle of a switch (CodeRabbit).
import { betweenSwitches } from "./system.js";
import { strictParams, errorText, revealParam, revealQuery } from "./helpers.js";

export function registerProxyTools(server: McpServer): void {
  server.registerTool("list_pending_requests", {
    description: `Requests that have started and have no response yet, oldest first, each with its age. A flow appears in query_flows only once its response arrives or it fails, so a request the server never answers -- a hung sign-up, a stalled upload -- is visible here and nowhere else while it hangs. Filter by simulator_udid, device_serial or client_ip. "evicted" counts in-flight requests pushed out by the bound (2,000 at once), so a list that is not all of them says so.`,
    inputSchema: strictParams({
      simulator_udid: z.string().optional().describe("Only this simulator's requests"),
      device_serial: z.string().optional().describe("Only this Android emulator's requests"),
      client_ip: z.string().optional().describe("Only this physical device's requests, by address"),
    }),
  }, async ({ simulator_udid, device_serial, client_ip }) => {
    try {
      const data = await apiRequest("GET", "/api/v1/proxy/flows/pending",
                                    { simulator_udid, device_serial, client_ip });
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("query_flows", {
    description: `Query captured HTTP flows from the network proxy. Filter by host, method, status code, and more.

For an Android emulator, filter by device_serial (e.g. emulator-5554): its traffic is NATed by the host, so every emulator on the machine arrives carrying the host's own address and client_ip cannot tell two of them apart, or either from the host. For physical devices, filter by client_ip to isolate that device's traffic — the recorded IP is in proxy_status cert_setup[udid].wifi_proxy_configs[ssid].client_ip. If filtering by client_ip returns nothing, check proxy_status for that device: wifi_proxy_stale:true means the proxy address on the device needs updating; a mismatched client_ip means the device got a new DHCP lease and record_device_proxy_config should be called again with the updated IP. If the result has \`truncated: true\`, flows in the window were evicted from the store (it holds 5,000) before you asked, so an empty or short answer -- or a \`total\` -- does NOT mean the request never happened; \`complete_after\` says from when the answer is whole. Pass \`since\` (e.g. just before the action you triggered) to ask only about the window you care about: evictions from before it do not flag the answer.`,
    inputSchema: strictParams({
      host: z.string().optional().describe("Filter by hostname (single host; use hosts for multiple)"),
      hosts: z.array(z.string()).optional().describe("Filter to flows matching any of these hostnames"),
      exclude_hosts: z.array(z.string()).optional().describe("Exclude flows matching any of these hostnames (analytics, SDKs, etc.)"),
      path_contains: z.string().optional().describe("Filter by path substring"),
      method: z
        .string()
        .optional()
        .describe("Filter by HTTP method (GET, POST, etc.)"),
      status_min: z
        .coerce.number()
        .optional()
        .describe("Minimum status code (e.g. 400 for errors)"),
      status_max: z
        .coerce.number()
        .optional()
        .describe("Maximum status code"),
      has_error: z
        .coerce.boolean()
        .optional()
        .describe("Filter to flows with connection errors"),
      scheme: z
        .enum(["http", "https"])
        .optional()
        .describe("Only http or https requests. http also lets an empty answer for a simulator whose HTTPS is passed through stand: the proxy sees its plain-http requests either way, so no simulator_tls_note is attached"),
      simulator_udid: z
        .string()
        .optional()
        .describe("Filter by simulator UDID (only flows from this simulator). If that simulator's TLS is passed through (it does not trust the CA), the result carries simulator_tls_note -- read it before concluding the app made no HTTPS requests."),
      device_serial: z
        .string()
        .optional()
        .describe("Filter to flows from this Android emulator (e.g. emulator-5554). Use this rather than client_ip for an emulator: every emulator on a host shares the host's address, so client_ip cannot tell two apart, or either from the host."),
      client_ip: z
        .string()
        .optional()
        .describe("Filter by client IP address (physical devices). Does not narrow to a single Android emulator — use device_serial."),
      since: z
        .string()
        .optional()
        .describe("Only flows whose request started at or after this time (ISO 8601). No offset means UTC. Also scopes the truncated check to this window."),
      until: z
        .string()
        .optional()
        .describe("Only flows whose request started at or before this time (ISO 8601). No offset means UTC."),
      detail: z
        .enum(["full", "summary"])
        .default("full")
        .describe("Detail level: 'full' includes headers/bodies, 'summary' returns only method/url/status/timing"),
      limit: z
        .coerce.number()
        .min(1)
        .max(1000)
        .default(100)
        .describe("Max flows to return"),
      offset: z.coerce.number().min(0).default(0).describe("Pagination offset"),
      reveal: revealParam,
    }),
  }, async ({
    host,
    hosts,
    exclude_hosts,
    path_contains,
    method,
    status_min,
    status_max,
    has_error,
    scheme,
    simulator_udid,
    device_serial,
    client_ip,
    since,
    until,
    detail,
    limit,
    offset,
    reveal,
  }) => {
    try {
      const data = await apiRequest("GET", "/api/v1/proxy/flows", {
        reveal: revealQuery(reveal),
        host,
        hosts,
        exclude_hosts,
        path_contains,
        method,
        status_min,
        status_max,
        has_error,
        scheme,
        simulator_udid,
        device_serial,
        client_ip,
        since,
        until,
        detail,
        limit,
        offset,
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

  server.registerTool("start_capture_session", {
    description: `Start a capture session to bracket a UI action and isolate its network flows. Returns a session ID.

Workflow:
1. start_capture_session (with optional host filters)
2. Perform UI actions (open deep link, tap buttons, etc.)
3. stop_capture_session → get only the flows from that window

Use exclude_hosts to filter out analytics/SDK noise (Firebase, AppsFlyer, Facebook, etc.). Use hosts to capture only specific API domains.`,
    inputSchema: strictParams({
      id: z.string().optional().describe("Custom session ID (auto-generated if omitted)"),
      hosts: z.array(z.string()).optional().describe("Only capture flows to these hosts"),
      exclude_hosts: z.array(z.string()).optional().describe("Exclude flows to these hosts (analytics, SDKs, etc.)"),
      simulator_udid: z.string().optional().describe("Filter to flows from this simulator. Under local capture or the system proxy the start first asks the simulator whether it trusts quern's CA: it installs it if auto_install_cert is set, and otherwise refuses with 428 -- capturing a simulator whose HTTPS cannot be read records nothing -- unless allow_passthrough is set. simulator_tls_note says when its TLS is passed through, or when it has refused the proxy's certificate (those requests failed and are not flows)."),
      allow_passthrough: z.boolean().optional().describe("Start even if simulator_udid does not trust the CA. Under local capture its apps work and its HTTPS is not captured; under the system proxy its HTTPS requests fail for as long as the session runs. Ask the user before passing this rather than installing the CA."),
      device_serial: z.string().optional().describe("Filter to flows from this Android emulator (e.g. emulator-5554)"),
      client_ip: z.string().optional().describe("Filter by client IP (physical devices). Does not narrow to one Android emulator."),
      detail: z
        .enum(["full", "summary"])
        .default("summary")
        .describe("Detail level for flows on stop: 'summary' (default, compact) or 'full' (includes headers/bodies)"),
    }),
  }, async ({ id, hosts, exclude_hosts, simulator_udid, device_serial, client_ip, detail, allow_passthrough }) => {
    try {
      const body: Record<string, unknown> = { detail };
      if (id !== undefined) body.id = id;
      if (hosts !== undefined) body.hosts = hosts;
      if (exclude_hosts !== undefined) body.exclude_hosts = exclude_hosts;
      if (simulator_udid !== undefined) body.simulator_udid = simulator_udid;
      if (device_serial !== undefined) body.device_serial = device_serial;
      if (client_ip !== undefined) body.client_ip = client_ip;
      if (allow_passthrough !== undefined) body.allow_passthrough = allow_passthrough;
      const data = await apiRequest("POST", "/api/v1/proxy/capture/start", undefined, body);
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("stop_capture_session", {
    description: `Stop a capture session and get the flows captured during that window. Returns flows (summary or full based on session config), a by_host breakdown, total count, and duration. \`truncated: true\` means flows from the session were evicted from the store, so the list is not everything the action caused.`,
    inputSchema: strictParams({
      session_id: z.string().describe("Session ID from start_capture_session"),
    }),
  }, async ({ session_id }) => {
    try {
      const data = await apiRequest("POST", "/api/v1/proxy/capture/stop", undefined, { session_id });
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("wait_for_flow", {
    description: `Wait for an HTTP flow matching filters to appear. Blocks server-side until a match is found or timeout expires. Always returns with matched:true/false — timeouts are not errors.

Use this after triggering a UI action to observe the resulting network request without polling. Auto-sets 'since' to 5 seconds before the call to catch flows that completed between the action and the wait call. On a timeout, \`truncated: true\` means a matching flow may have arrived and been evicted before it was seen -- not that it never happened.`,
    inputSchema: strictParams({
      host: z.string().optional().describe("Filter by hostname"),
      path_contains: z
        .string()
        .optional()
        .describe("Filter by path substring"),
      method: z
        .string()
        .optional()
        .describe("Filter by HTTP method (GET, POST, etc.)"),
      status_min: z
        .coerce.number()
        .optional()
        .describe("Minimum status code (e.g. 400 for errors)"),
      status_max: z.coerce.number().optional().describe("Maximum status code"),
      has_error: z
        .coerce.boolean()
        .optional()
        .describe("Filter to flows with connection errors"),
      scheme: z
        .enum(["http", "https"])
        .optional()
        .describe("Only http or https requests. http also lets an empty answer for a simulator whose HTTPS is passed through stand: the proxy sees its plain-http requests either way, so no simulator_tls_note is attached"),
      simulator_udid: z
        .string()
        .optional()
        .describe(
          "Filter by simulator UDID (only flows from this simulator)." +
          " If that simulator's TLS is passed through (it does not trust the CA), the result carries simulator_tls_note -- read it before concluding the app made no HTTPS requests."
        ),
      device_serial: z
        .string()
        .optional()
        .describe("Wait only for flows from this Android emulator (e.g. emulator-5554). client_ip cannot narrow to one — every emulator on a host arrives as the host."),
      client_ip: z
        .string()
        .optional()
        .describe("Filter by client IP address (physical devices). Does not narrow to one Android emulator."),
      timeout: z
        .coerce.number()
        .min(0.1)
        .max(60)
        .default(10)
        .describe("Max wait time in seconds (default 10, max 60)"),
      interval: z
        .coerce.number()
        .min(0.1)
        .max(5)
        .default(0.5)
        .describe("Poll interval in seconds (default 0.5)"),
      reveal: revealParam,
    }),
  }, async ({
    host,
    path_contains,
    method,
    status_min,
    status_max,
    has_error,
    scheme,
    simulator_udid,
    device_serial,
    client_ip,
    timeout,
    interval,
    reveal,
  }) => {
    try {
      const body: Record<string, unknown> = {};
      if (reveal !== undefined) body.reveal = reveal;
      if (host !== undefined) body.host = host;
      if (path_contains !== undefined) body.path_contains = path_contains;
      if (method !== undefined) body.method = method;
      if (status_min !== undefined) body.status_min = status_min;
      if (status_max !== undefined) body.status_max = status_max;
      if (has_error !== undefined) body.has_error = has_error;
      if (scheme !== undefined) body.scheme = scheme;
      if (simulator_udid !== undefined)
        body.simulator_udid = simulator_udid;
      if (device_serial !== undefined) body.device_serial = device_serial;
      if (client_ip !== undefined) body.client_ip = client_ip;
      body.timeout = timeout;
      body.interval = interval;

      // Extended HTTP timeout so the MCP client doesn't time out before the server
      const httpTimeoutMs = timeout * 1000 + 5000;

      const data = await apiRequest(
        "POST",
        "/api/v1/proxy/flows/wait",
        undefined,
        body,
        httpTimeoutMs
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

  server.registerTool("get_flow_detail", {
    description: `Get full request/response detail for a single captured HTTP flow, including headers and bodies. Secret headers, token-like query parameters, and secret fields in JSON and form bodies (password, access_token, client_secret...) are redacted (see reveal); other bodies are shown as captured, and redaction_note names them. A 404 on an id from an earlier query may mean the flow was evicted; the error says so when the store has evicted anything.`,
    inputSchema: strictParams({
      flow_id: z.string().describe("The flow ID to retrieve"),
      reveal: revealParam,
    }),
  }, async ({ flow_id, reveal }) => {
    try {
      const data = await apiRequest(
        "GET",
        `/api/v1/proxy/flows/${encodeURIComponent(flow_id)}`,
        { reveal: revealQuery(reveal) },
      );

      // Try to parse JSON body strings into objects so they render
      // as structured JSON instead of escaped strings
      const record = data as Record<string, Record<string, unknown>>;
      for (const key of ["request", "response"]) {
        const section = record?.[key];
        if (section?.body && typeof section.body === "string") {
          try {
            section.body = JSON.parse(section.body as string);
          } catch {
            // Not JSON — keep as string
          }
        }
      }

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

  server.registerTool("proxy_status", {
    description: `Check proxy state and configuration. Returns status (running/stopped/error),
port, flows captured, intercept state, mock rules count, system proxy state,
local_capture mode, and local_ip.

The system_proxy field shows whether the macOS system proxy is currently
configured. If null/false, the user's browser works normally and traffic
is NOT being captured.

The local_capture field is the list of entries being captured via mitmproxy
local mode -- names, PIDs or ! exclusions (see set_local_capture). It is shared
by every simulator: to see one simulator's traffic, filter flows by simulator_udid
rather than changing this list. When non-empty, traffic from those processes is transparently captured
without needing a system proxy. Empty list means disabled.
Name the process that actually makes the requests: Safari's traffic leaves through
com.apple.WebKit.Networking, not MobileSafari, so ["MobileSafari"] alone captures
nothing. The default is ["MobileSafari", "com.apple.WebKit.Networking"].
Use set_local_capture to change the process list on the fly.

The session_proxies field lists session proxies running beside the main one
(add_session_capture): the processes each captures, the simulators it was asked
for and how many sessions use it. In shared visibility (the default) every
caller sees all of them; in blind mode a client key sees only those its own
capture uses, and only its own names on them.

The simulator_tls field (present while local capture is on) says, per booted
simulator, whether its TLS is "decrypted" or "passed_through" -- passed
through when it does not trust the mitmproxy CA, so its apps work but its
HTTPS never shows up as flows. Each entry gives the reason, the fix, and how
many connections were passed through. Check it before concluding a
simulator's app made no requests. A simulator that has just booted or
rebooted is passed through until it is confirmed, which happens on its first
connection; a connection opened before that stays undecrypted while it stays
open. A "simulator_trust_check_failed" warning means simulators could not be
listed, so everything is being passed through.

The local_ip field is the Mac's outward-facing IP address — use this as a
fallback proxy address when configuring a physical device's Wi-Fi proxy settings,
but prefer client_ip-based subnet detection (handled automatically by record_device_proxy_config).

Each entry in cert_setup (keyed by device UDID) includes:
- wifi_proxy_configs: dict keyed by SSID (Wi-Fi network name), each entry has:
    proxy_host: Mac IP configured on the device for this network
    proxy_port: Port configured (typically 9101)
    client_ip: Device's LAN IP on that network (for flow filtering)
    set_at: ISO 8601 timestamp of when the config was recorded
- wifi_proxy_stale: true if no stored network's proxy_host matches the current Mac IP
  for that subnet. This handles multi-network (home/work) and multi-interface scenarios.
  If stale, reconfigure the device's Wi-Fi proxy and call record_device_proxy_config.
- active_wifi_network: SSID whose config is currently active (proxy_host matches current
  Mac IP for that subnet). Null if no network is active/matching.

TROUBLESHOOTING — no traffic from a physical device:
1. wifi_proxy_stale: true → the Mac's IP on this subnet changed (different network or
   DHCP lease). Update the device's Settings (Wi-Fi > network > Configure Proxy > Manual)
   with the new IP, then call record_device_proxy_config with the current ssid and client_ip.
   This can be done fully via WDA automation — see quern://guide/devices/physical-proxy,
   "Autonomous proxy reconfiguration".
2. wifi_proxy_configs: null → the device has never been configured. Run the full
   physical device setup: configure the Wi-Fi proxy and install and trust the cert in
   the order proxy_setup_guide gives (proxy first: the cert comes from
   http://mitm.it/cert/cer, which the proxy serves), then call
   record_device_proxy_config -- a step of its own, which the guide does not list.
   Each step can be driven on the device with WDA; quern://guide/devices/physical-proxy shows how for
   the Wi-Fi proxy screen.
3. wifi_proxy_stale: false and active_wifi_network is set, but still no flows → check:
   - The proxy is running (status: "running")
   - The cert is trusted on the device (Settings > General > About > Certificate Trust Settings)
   - Use the client_ip from the active network config as the filter on query_flows.
     If the device got a new DHCP lease, call record_device_proxy_config again with the
     updated client_ip (visible in Settings > Wi-Fi > (network) > IP Address).

cert_setup is filtered by default to currently-visible devices (deleted simulators and disconnected physical devices are hidden from the routine response). Pass include_offline=true to see the full historical record — useful for debugging "I configured this device last week, where did it go?". The persisted cert-state.json file always retains the full history regardless of this flag.

network_state surfaces the Mac's current Wi-Fi/network identity from a background poll that fires every ~15s. Fields:
- ssid, local_ip: current values.
- last_polled_at: how fresh the snapshot is.
- last_changed_at, previous_ssid, previous_local_ip, last_change_reason: populated when the monitor detected a change since server start. Reason codes: ssid_changed, ip_changed_same_ssid, ssid_and_ip_changed.
- recent_changes: short ring of recent change events (capped at 10).

When traffic capture suddenly stops working on a physical device, check network_state alongside cert_setup[udid].wifi_proxy_stale: if last_changed_at is recent, the laptop just moved networks (or got a new DHCP lease) and the device's stored proxy_host is now wrong. Update Wi-Fi proxy on the device, then call record_device_proxy_config with the new ssid + client_ip. \`flow_store\` gives the flow store's capacity, intake (\`added\`), evictions and the span it still holds; \`flows_captured\` is only what survived.`,
    inputSchema: strictParams({
      include_offline: z
        .coerce.boolean()
        .optional()
        .describe(
          "Include cert_setup entries for devices that aren't currently visible (default: false)"
        ),
    }),
  }, async ({ include_offline }) => {
    try {
      const params: Record<string, string> = {};
      if (include_offline !== undefined) params.include_offline = String(include_offline);
      const data = await apiRequest("GET", "/api/v1/proxy/status", params);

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

  server.registerTool("verify_proxy_setup", {
    description: `Verify that mitmproxy CA certificate is installed on simulator(s). Performs ground-truth verification by querying the simulator's TrustStore database. Works for both booted and shutdown simulators. Use this to check if proxy setup is complete before capturing traffic. Returns detailed installation status per device with timestamps, and detects devices that may have been erased.

IMPORTANT: Prefer omitting udid to check all devices in a single call (~1-2s total). Do NOT loop over individual UDIDs — the batch call is just as fast and avoids N redundant round-trips. Filter the results client-side if you only need a subset (e.g. iPhones only).`,
    inputSchema: strictParams({
      udid: z
        .string()
        .optional()
        .describe(
          "Specific simulator UDID to verify. If omitted, verifies devices matching the state/type filters."
        ),
      state: z
        .enum(["booted", "shutdown"])
        .optional()
        .default("booted")
        .describe("Filter by device state. Defaults to 'booted' to avoid checking all ~38 simulators."),
      device_type: z
        .enum(["simulator", "device"])
        .optional()
        .default("simulator")
        .describe("Filter by device type. Defaults to 'simulator' since cert verification is primarily for simulators."),
    }),
  }, async ({ udid, state, device_type }) => {
    try {
      const body: Record<string, unknown> = {};
      if (udid !== undefined) body.udid = udid;
      if (state) body.state = state;
      if (device_type) body.device_type = device_type;

      const data = await apiRequest(
        "POST",
        "/api/v1/proxy/cert/verify",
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

  server.registerTool("install_proxy_cert", {
    description: `Install the mitmproxy CA certificate on iOS simulators and Android emulators. Required for HTTPS traffic capture. Idempotent by default — skips devices that already have the cert installed. Use force to reinstall.

iOS simulators: Always works (simctl keychain).

Android emulators: Requires a rootable image (Google APIs, NOT Google Play). Google Play images have a locked system partition. If the user's emulator is a Google Play image, suggest creating a Google APIs AVD instead — it's identical for app development (apps are installed via adb, not Play Store). The tool will auto-detect and return a helpful error if the image isn't rootable.

Does NOT route the device through the proxy. On Android, call record_device_proxy_config with apply=true for that — it works without the cert (plain HTTP needs none) and is required before the device can reach mitm.it, which the proxy itself serves.

When udid is omitted, resolution order is: (1) the active device set via resolve_device, if any — (2) otherwise, all booted simulators and rootable Android emulators in a single batch call. Do NOT loop over individual UDIDs — the batch path is just as fast and avoids N redundant round-trips.

Physical iOS and Android devices are not eligible for automated install. iOS physicals require manual installation via Settings > General > VPN & Device Management; Android physicals require root access. Calls targeting a physical UDID are rejected with a 400 and guidance.`,
    inputSchema: strictParams({
      udid: z
        .string()
        .optional()
        .describe(
          "Specific device UDID. If omitted, uses the active device, or falls back to all booted simulators and rootable Android emulators."
        ),
      force: z
        .coerce.boolean()
        .optional()
        .describe(
          "Force reinstall even if cert is already present (default: false)"
        ),
    }),
  }, async ({ udid, force }) => {
    try {
      const body: Record<string, unknown> = {};
      if (udid !== undefined) body.udid = udid;
      if (force !== undefined) body.force = force;

      const data = await apiRequest(
        "POST",
        "/api/v1/proxy/cert/install",
        undefined,
        Object.keys(body).length > 0 ? body : undefined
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

  server.registerTool("start_proxy", {
    description: `Start the mitmproxy network capture.

IMPORTANT: By default, this does NOT configure the system proxy.
The proxy will listen on the specified port but traffic won't be
routed through it until you call configure_system_proxy.

For SIMULATORS: The proxy automatically configures per-simulator proxy
settings on all booted simulators that have the mitmproxy CA cert installed.
Simulator traffic is captured without affecting the host's browser or network.
Check the simulator_proxy field in proxy_status to see which simulators are configured.

For PHYSICAL DEVICES: You still need to call configure_system_proxy to route
traffic through mitmproxy (or configure the device's Wi-Fi proxy settings manually).

WORKFLOW (simulators — zero setup):
1. Call start_proxy → simulators are auto-configured
2. Run your tests → traffic appears in flow capture
3. Call stop_proxy when done

WORKFLOW (physical devices):
1. Call start_proxy (proxy listens, system proxy stays OFF)
2. When ready to capture: call configure_system_proxy
3. Run your tests/capture traffic
4. When done: call unconfigure_system_proxy (restore user's browser)

NOTE: If local_capture is enabled (check proxy_status), all local traffic
including simulator traffic is captured transparently without any proxy
configuration needed.

CERTIFICATE CHECK (system_proxy: true only). Refuses with HTTP 428 when a
booted simulator does not trust the mitmproxy CA and auto_install_cert is off,
the same refusal configure_system_proxy returns and for the same reason. It is
NOT transient. Do not route around it by calling this tool after
configure_system_proxy refused -- it is the same gate, and reaching the
configured state another way recreates exactly the silent HTTPS failure the
refusal exists to prevent.`,
    inputSchema: strictParams({
      port: z
        .coerce.number()
        .optional()
        .describe("Port for the mitmproxy listener (default: 9101)"),
      listen_host: z
        .string()
        .optional()
        .describe("Host to listen on (default: 0.0.0.0)"),
      // Accepts a real boolean or the two string spellings, and nothing else.
      // `z.coerce.boolean()` was wrong in the dangerous direction -- every
      // non-empty string is truthy, so "false" turned the system proxy ON --
      // and a plain `z.boolean()` would reject "true", which used to work.
      system_proxy: z
        .union([z.boolean(), z.enum(["true", "false"]).transform((v) => v === "true")])
        .optional()
        .describe(
          "Configure macOS system proxy automatically (default: false). Only set to true if you need immediate capture without manual control. With this set, the call takes the same certificate check as configure_system_proxy and can refuse with 428 -- starting the listener alone routes nothing and is never refused."
        ),
      skip_cert_check: z
        .boolean()
        .optional()
        .describe(
          "DEPRECATED (#414), to be removed -- install the CA (install_proxy_cert) or set " +
          "auto_install_cert instead; the response carries a deprecations note when it is used. " +
          "Starts and configures the system proxy even when a booted simulator " +
          "does not trust the mitmproxy CA. Only applies with system_proxy: true."
        ),
    }),
  }, async ({ port, listen_host, system_proxy, skip_cert_check: skipCertCheck }) => {
    try {
      const body: Record<string, unknown> = {};
      if (port !== undefined) body.port = port;
      if (listen_host !== undefined) body.listen_host = listen_host;
      if (system_proxy !== undefined) body.system_proxy = system_proxy;
      if (skipCertCheck) body.skip_cert_check = true;

      const data = await apiRequest(
        "POST",
        "/api/v1/proxy/start",
        undefined,
        Object.keys(body).length > 0 ? body : undefined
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

  server.registerTool("stop_proxy", {
    description: `Stop the mitmproxy network capture. Automatically restores the macOS system proxy to its pre-Quern state if it was configured.`,
    inputSchema: strictParams({}),
  }, async () => {
    try {
      const data = await apiRequest("POST", "/api/v1/proxy/stop");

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

  server.registerTool("get_flow_summary", {
    description: `Get an LLM-optimized summary of recent HTTP traffic. Groups by host, shows errors, slow requests, and overall statistics. Supports cursor-based polling for efficient delta updates.

For an Android emulator, pass device_serial (e.g. emulator-5554) — its traffic arrives as the host's address, so client_ip cannot narrow to one emulator. For physical devices, pass client_ip to isolate that device's traffic — the recorded IP is in proxy_status cert_setup[udid].wifi_proxy_configs[ssid].client_ip. If no flows appear, check proxy_status: wifi_proxy_stale:true means the device proxy needs reconfiguring; a mismatched client_ip means the device's IP changed and record_device_proxy_config should be called again with the new IP. If \`truncated\` is true, flows in the window were evicted and the counts may be low. The cursor follows arrival order: a delta returns every flow that finished since the last summary, including requests that started before it. If \`cursor_reset\` is true, the cursor could not be honoured (the server restarted, or the cursor is ahead of anything the server has numbered) and the result covers the window instead; a string that is not a cursor is refused with an error.`,
    inputSchema: strictParams({
      window: z
        .enum(["30s", "1m", "5m", "15m", "1h"])
        .default("5m")
        .describe("Time window to summarize"),
      host: z
        .string()
        .optional()
        .describe("Filter to a specific host"),
      since_cursor: z
        .string()
        .optional()
        .describe(
          "Cursor from a previous summary response — returns only new activity since then"
        ),
      simulator_udid: z
        .string()
        .optional()
        .describe("Filter to flows from a specific simulator UDID. If that simulator's TLS is passed through (it does not trust the CA), the result carries simulator_tls_note -- read it before concluding the app made no HTTPS requests."),
      device_serial: z
        .string()
        .optional()
        .describe("Filter to flows from this Android emulator (e.g. emulator-5554). Use this rather than client_ip for an emulator: every emulator on a host shares the host's address, so client_ip cannot tell two apart, or either from the host."),
      client_ip: z
        .string()
        .optional()
        .describe("Filter by client IP address (physical devices). Does not narrow to a single Android emulator — use device_serial."),
    }),
  }, async ({ window, host, since_cursor, simulator_udid, device_serial, client_ip }) => {
    try {
      const data = await apiRequest("GET", "/api/v1/proxy/flows/summary", {
        window,
        host,
        since_cursor,
        simulator_udid,
        device_serial,
        client_ip,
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

  server.registerTool("proxy_setup_guide", {
    description: `Get device proxy configuration instructions with auto-detected local IP. Includes steps for both simulator and physical device setup. For physical devices, the response includes cert_install_url — the URL to download the Quern CA cert from Safari on the device. Follow the order the steps give: configure the Wi-Fi proxy first, because the cert is served by the proxy itself (http://mitm.it/cert/cer), then install and trust it. You can perform all of these steps yourself using WDA tools (launch_app to open Safari/Settings, tap_element to navigate, type_text to enter URLs and values). See docs/physical-device-cert-setup.md for the step-by-step tool sequence.`,
    inputSchema: strictParams({}),
  }, async () => {
    try {
      const data = await apiRequest("GET", "/api/v1/proxy/setup-guide");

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

  server.registerTool("configure_system_proxy", {
    description: `Manually configure macOS system proxy to route through mitmproxy.

Use this after start_proxy when you're ready to begin capturing traffic.
Remember to call unconfigure_system_proxy when done to restore the user's browser.

NOTE: The proxy must be running first (call start_proxy).

CERTIFICATE CHECK. This refuses with HTTP 428 when a booted simulator does not trust the mitmproxy CA, because capturing in that state fails every HTTPS request from that device with no indication the proxy is the cause -- what the user sees is a blank screen or an app with no network, and the natural next move is to debug the app. The refusal is NOT a transient error and retrying will not clear it. The response body names the affected devices and the resolutions: install_proxy_cert on each device, set auto_install_cert so Quern handles it from now on, capture with set_local_capture instead (which passes such a simulator through), or shut the simulator down.

Ask the user which they want before acting -- installing a root certificate authority is a larger and longer-lived commitment than enabling capture, so it needs their consent, the same way update_quern does. (skip_cert_check, which proceeded anyway, is deprecated.)`,
    inputSchema: strictParams({
      interface: z
        .string()
        .optional()
        .describe("Network interface name (e.g. 'Wi-Fi'). Auto-detected if omitted."),
      skip_cert_check: z
        .boolean()
        .optional()
        .describe(
          "DEPRECATED (#414), to be removed -- install the CA (install_proxy_cert) or set " +
          "auto_install_cert instead; the response carries a deprecations note when it is used. " +
          "Configures the proxy even when a booted simulator does not trust the " +
          "mitmproxy CA, which fails every HTTPS request from that device."
        ),
    }),
  }, async ({ interface: iface, skip_cert_check: skipCertCheck }) => {
    try {
      const body: Record<string, unknown> = {};
      if (iface) body.interface = iface;
      if (skipCertCheck) body.skip_cert_check = true;
      const data = await apiRequest(
        "POST",
        "/api/v1/proxy/configure-system",
        undefined,
        Object.keys(body).length ? body : undefined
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

  server.registerTool("unconfigure_system_proxy", {
    description: `Restore macOS system proxy to its pre-Quern state.

IMPORTANT: Always call this when you finish capturing traffic to restore
the user's browser functionality. The proxy server will keep running in
the background and can be re-enabled with configure_system_proxy.`,
    inputSchema: strictParams({}),
  }, async () => {
    try {
      const data = await apiRequest(
        "POST",
        "/api/v1/proxy/unconfigure-system"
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

  server.registerTool("record_device_proxy_config", {
    description: `Point a device at the Quern proxy, or record that someone else did. ` +
    `On Android, pass apply=true and Quern writes the setting itself over adb — no root, ` +
    `no Settings screen, on any device or emulator — then bounces Wi-Fi so it takes effect, ` +
    `since some devices read the setting only when the network attaches. ` +
    `On iOS the proxy is still configured by hand in Settings > Wi-Fi; call this afterwards to record it, ` +
    `and apply/clear are refused rather than silently ignored. ` +
    `Pass clear=true to undo it — the setting survives reboots, and a device left pointing at a proxy ` +
    `that is no longer listening has no working network. ` +
    `An Android device that already had a global proxy (a corporate or lab one) gets it back on clear: ` +
    `apply reads it first and reports it as previous_proxy, and clear puts it back (restored_proxy) or ` +
    `deletes the setting when there was none -- unless restore=false, which removes it outright and ` +
    `forgets the old one: the reset for a shared or remote device. Apply is refused, changing nothing, when the device's ` +
    `current setting cannot be read (502) or recorded (500). ` +
    `On Android, ssid and client_ip are read off the device when omitted, so prefer omitting them to guessing. ` +
    `The proxy host is the Mac interface on the device's own subnet; the port comes from the running proxy. ` +
    `Check network_reattached and hint in the response: applied means the setting was written, ` +
    `not that traffic is flowing yet. ` +
    `client_ip also enables per-device flow filtering on query_flows/get_flow_summary. ` +
    `An applied answer's https says whether HTTPS will work there: ca_install (automatic: a rootable ` +
    `build, install_proxy_cert installs the CA; manual: quern cannot, and the note gives two ways for ` +
    `your own app -- trust quern's CA in its debug build, with nothing on the device, or install it ` +
    `as a user certificate, and only apps that trust those decrypt; unknown), ca_trusted, and a note. ` +
    `A proxy applied by a session that holds the device is cleared when that hold ends, and after ` +
    `use_remote the next reservation's Android devices are routed through the new server's proxy.`,
    inputSchema: strictParams({
      udid: z.string().describe("Device UDID"),
      ssid: z
        .string()
        .optional()
        .describe(
          "Wi-Fi network name. Optional on Android, where Quern reads it from the device; " +
          "supply it on iOS (visible at the top of Settings > Wi-Fi)."
        ),
      client_ip: z
        .string()
        .optional()
        .describe(
          "Device's LAN IP address. Optional on Android, where Quern reads it from the device; " +
          "on iOS see Settings > Wi-Fi > (network) > IP Address. " +
          "Used to find the correct Mac interface IP and to filter captured flows."
        ),
      apply: z
        .boolean()
        .optional()
        .describe(
          "Android only: write the proxy setting to the device over adb and reattach the network, " +
          "rather than only recording it. Refused with 400 on iOS."
        ),
      clear: z
        .boolean()
        .optional()
        .describe(
          "Android only: put back the proxy the device had before apply (or unset it if it had none; " +
          "with restore=false, unset it regardless), " +
          "and forget every config recorded for it. " +
          "Use this to undo apply, and to rescue a device pointing at a proxy that is gone."
        ),
      restore: z
        .boolean()
        .optional()
        .describe(
          "With clear=true only: false removes the proxy outright instead of putting back the one " +
          "from before apply, and forgets that one (discarded_proxy says what it was). Use it to " +
          "reset a shared or remote device to no proxy when its history is unknown; not on a " +
          "phone whose own proxy (a corporate or lab one) its user needs."
        ),
    }),
  }, async ({ udid, ssid, client_ip, apply, clear, restore }) => betweenSwitches(async () => {
    try {
      const body: Record<string, unknown> = { udid };
      if (ssid !== undefined) body.ssid = ssid;
      if (apply !== undefined) body.apply = apply;
      if (clear !== undefined) body.clear = clear;
      if (restore !== undefined) body.restore = restore;
      if (client_ip !== undefined) body.client_ip = client_ip;
      const data = await apiRequest(
        "POST",
        "/api/v1/proxy/device-proxy-config",
        undefined,
        body
      ) as { applied?: boolean; cleared?: boolean; ends_with_hold?: boolean } | null;
      // Kept, so a use_remote switch routes the next server's Android
      // devices too (carried.ts, #582) -- only one that ends with this hold,
      // which the old server then clears; one applied without a hold stays
      // where it is, and is not copied (review).
      if (data?.applied && data.ends_with_hold === true) recordDeviceProxy(udid, true);
      else if (data?.cleared) recordDeviceProxy(udid, false);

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
  }));

  server.registerTool("set_bypass", {
    description: `Add domain patterns to the proxy bypass allowlist. Traffic to bypassed domains gets true TLS passthrough — no certificate replacement, no interception, no capture. Uses glob/fnmatch patterns.

Essential for cert-pinned services (e.g. *.apple.com during app installation) that reject mitmproxy's CA certificate. Bypass patterns persist until cleared with clear_bypass or the proxy is stopped; the restart set_local_capture makes keeps them.

The bypass_patterns field in proxy_status shows the current list.`,
    inputSchema: strictParams({
      patterns: z
        .array(z.string())
        .describe(
          'Domain patterns to bypass (e.g. ["*.apple.com", "*.icloud.com"]). ' +
          'Supports glob syntax: * matches any characters.'
        ),
    }),
  }, async ({ patterns }) => {
    try {
      const data = await apiRequest(
        "POST",
        "/api/v1/proxy/bypass",
        undefined,
        { patterns }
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

  server.registerTool("clear_bypass", {
    description: `Remove domain patterns from the proxy bypass allowlist, or clear all patterns. After clearing, traffic to those domains will be intercepted and captured normally.`,
    inputSchema: strictParams({
      patterns: z
        .array(z.string())
        .optional()
        .describe(
          "Specific patterns to remove. Omit to clear all bypass patterns."
        ),
    }),
  }, async ({ patterns }) => {
    try {
      let data;
      if (patterns && patterns.length > 0) {
        data = await apiRequest(
          "DELETE",
          "/api/v1/proxy/bypass",
          { patterns: patterns.join(",") }
        );
      } else {
        data = await apiRequest("DELETE", "/api/v1/proxy/bypass");
      }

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

  server.registerTool("set_local_capture", {
    description: `Set the list of processes for local capture mode. Uses mitmproxy's
macOS System Extension to transparently capture traffic from specific processes
without configuring a system proxy.

FROM A REMOTE CLIENT, or only for your own work on a simulator you hold: use
add_session_capture instead. It captures an app without changing this list or
restarting the proxy, and a client key cannot call this tool.

ONE SIMULATOR? Don't configure anything here. Capture is by process and spans
every simulator on the Mac; it cannot be scoped to one device. Per-simulator is
a FILTER: every captured flow is attributed to its simulator through process
ancestry, so pass simulator_udid to query_flows, get_flow_summary, wait_for_flow
or start_capture_session. That attribution includes the simulator's WebKit
traffic. An entry here matching a UDID catches only processes whose executable
path contains it, which is not the same set.

ENTRY SYNTAX. Each entry goes to mitmproxy's local mode unchanged, so it takes
mitmproxy's forms, not only names:
- a name matches as a case-sensitive SUBSTRING of the process's full executable
  path -- the same path flows report as source_process, so any fragment of it
  works, not just the final component;
- a bare number is a PID;
- a leading ! excludes, either form: "!12345", "!Helper".
Entries apply in order and the FIRST one sets the starting point. A list that
begins with an exclusion captures EVERY process on the Mac except the ones
excluded, and the minimum below is appended after your entries, so it does not
narrow that. Such a list is REFUSED with 400 unless you pass whole_mac: true.
To drop one process from a capture, put the exclusion after an include:
["MyApp", "!12345"], not ["!12345"].

Restarts the proxy automatically to apply the new configuration — no server
restart needed. Pass an empty list to disable local capture. Mocks, bypass
patterns and intercepts are kept across that restart; open
connections are reset and held flows are released unmodified. When the proxy
was running, the response's restart field says so: connections_reset,
held_flows_released (a count), and restored: {mock_rules: count,
bypass_patterns: count, intercepts: count, intercept: the first every-device
intercept's pattern or null, even when scoped ones were restored}, or null
itself if the
proxy failed to come back up or could not be sent them -- the server keeps
them and sends them at the next start_proxy. The call returns once the new
proxy is serving with its rules applied, about a second; confirmed: true says
so. confirmed: false means that did not happen within 5 s, and traffic may not
be captured or mocked yet.

SETS THE LIST, but a minimum is always kept. Naming ["MyApp"] no longer drops
MobileSafari or com.apple.WebKit.Networking: a webview's requests leave through
WebKit and an OAuth hand-off goes through Safari, so removing them silently
stopped capturing the traffic people were usually looking for. What was added
for you comes back as capture_added on the response, and anything your list
did drop as capture_removed -- read them rather than the server log.

It is still a set rather than an add for everything else, so read proxy_status
first and pass processes you want kept. The HTTP endpoint takes only: true to
capture exactly your list for the running server; it is not exposed here yet.
Note what only does NOT mean: the flag is not stored, but the list it writes
IS, so it replaces whatever was configured before and start-up widens that
stored list again. It is a one-shot narrowing, not a temporary view.

SIMULATORS THAT DO NOT TRUST THE CA. Capture is NOT refused over them. Their
TLS is passed through untouched instead of decrypted: their apps keep working,
but their HTTPS requests never appear as flows. The response's simulator_tls
lists every booted simulator as "decrypted" or "passed_through", with the
reason and the fix -- read it, because a passed-through simulator otherwise
looks exactly like an app making no requests. To decrypt one, install the CA
on it (install_proxy_cert): new connections are decrypted within seconds, with
no restart; ones already open stay as they were until they close.
With auto_install_cert on, the CA is installed first and everything is
decrypted. Installing a root CA is the user's decision -- ask before doing it,
unless proxy_status shows auto_install_cert: true, which is their standing yes.

On first use, macOS will prompt to allow the Mitmproxy Redirector system
extension in System Settings > Privacy & Security.`,
    inputSchema: strictParams({
      processes: z
        .array(z.string())
        .describe(
          'Entries to capture: a name (case-sensitive substring of the executable path shown as source_process on flows), a PID, or either prefixed with ! to exclude. Order matters: a list that starts with an exclusion captures every other process on the Mac. For web traffic include com.apple.WebKit.Networking -- Safari and in-app web views egress through it, so ["MobileSafari"] alone captures nothing. Default: ["MobileSafari", "com.apple.WebKit.Networking"], and those two are kept even when you name others. Replaces the rest of the current list; empty list disables local capture.'
        ),
      skip_cert_check: z
        .boolean()
        .optional()
        .describe(
          "DEPRECATED (#414), to be removed -- install the CA (install_proxy_cert) or set " +
          "auto_install_cert instead; the response carries a deprecations note when it is used. " +
          "Also decrypts simulators the trust check could not vouch for. Never " +
          "one known not to trust the CA: that one is always passed through."
        ),
      whole_mac: z
        .boolean()
        .optional()
        .describe(
          "Allow a list that starts with an exclusion, which captures EVERY " +
          "process on the Mac except those excluded. Refused without this. " +
          "Only pass it when the user has asked to capture the whole machine; " +
          "to narrow a capture, put exclusions after an include instead."
        ),
    }),
  }, async ({ processes, skip_cert_check: skipCertCheck, whole_mac: wholeMac }) => {
    try {
      const body: Record<string, unknown> = { processes };
      if (skipCertCheck) body.skip_cert_check = true;
      if (wholeMac) body.whole_mac = true;
      const data = await apiRequest(
        "POST",
        "/api/v1/proxy/local-capture",
        undefined,
        body
      );

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      // The "is it running?" hint is for a transport failure. A refusal the
      // server deliberately returned -- the whole-Mac 400 above says in terms
      // that retrying will not clear it -- is not helped by being told the
      // server may be down, and reads as a contradiction of the advice it
      // follows.
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("add_session_capture", {
    description: `Capture an app's traffic on a simulator you hold, without changing the
server's local capture list or restarting its proxy. Use this, not
set_local_capture, from a remote client (a client key cannot change that list)
or whenever you only need capture for your own work. Simulators only: an
Android device is refused (422) -- route it through the proxy with
record_device_proxy_config apply=true and filter its flows by device_serial --
and so is a physical iPhone, which is captured through its Wi-Fi proxy
(proxy_setup_guide).

You must hold the simulator (reserve_devices). Names the main proxy already
captures are served by it; names another session already asked for share its
session proxy; any others get a new session proxy -- a second mitmdump
capturing just those processes. Nothing restarts and nobody's connections drop.
Flows are tagged with their simulator, so query_flows/get_flow_summary with
simulator_udid show your device's traffic whichever proxy carried it. Mocks,
intercepts and bypass patterns apply to every proxy.

Capture covers NEW connections: an app already running keeps the connections
it has open uncaptured. Relaunch the app after this call to capture everything.

Capture is by process name, so a session proxy captures its names on every
simulator, not only yours -- as the main proxy's list does. Which flows you can
see is the server's visibility mode, not this tool: in shared mode (the
default) every device's, in blind mode only those of devices you hold. It never
captures the Mac's own processes.

The capture lasts while you hold the simulator, and ends when you release it
(or remove_session_capture). Names are process names, as for set_local_capture
(the app's executable name, not its bundle id); a client may not use
exclusions (!name) or PIDs. A client key may be using at most 4 session
proxies at once (429 names them: hand some back first) and ask for at most 16
names per call. MobileSafari and com.apple.WebKit.Networking are
added unless only is set, so in-app web views are captured too.

The response says which names each proxy serves (main_proxy, shared,
started), whether a started proxy confirmed it is capturing (confirmed), and
the simulator's TLS state (simulator_tls): a simulator that does not trust the
CA is refused with 428 unless allow_passthrough is set, or the CA is installed
first when the server's auto_install_cert is on.`,
    inputSchema: strictParams({
      simulator_udid: z.string().describe("The simulator to capture for. You must hold it. Not an Android device or a physical iPhone (refused with 422; see the description)."),
      processes: z
        .array(z.string())
        .min(1)
        .describe("Process names to capture, e.g. [\"Metatext\"] -- the app's executable name."),
      only: z
        .boolean()
        .optional()
        .describe("Capture exactly these processes, without adding MobileSafari and com.apple.WebKit.Networking."),
      allow_passthrough: z
        .boolean()
        .optional()
        .describe("Capture a simulator that does not trust the CA anyway; its HTTPS is passed through, not decrypted."),
    }),
  }, ({ simulator_udid, processes, only, allow_passthrough }) => betweenSwitches(async () => {
    try {
      const body: Record<string, unknown> = { simulator_udid, processes };
      if (only) body.only = true;
      if (allow_passthrough) body.allow_passthrough = true;
      const data = await apiRequest("POST", "/api/v1/proxy/session-capture", undefined, body);
      recordCapture(simulator_udid, { processes, ...(only ? { only } : {}),
                                      ...(allow_passthrough ? { allow_passthrough } : {}) });
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return { content: [{ type: "text" as const, text: errorText(e) }], isError: true };
    }
  }));

  server.registerTool("remove_session_capture", {
    description: `Hand back capture you asked for with add_session_capture: all of it, or
only one simulator's, or only some processes. A session proxy captures every name
it was started with and stops only once none of them is claimed by anyone, so a
name you remove can go on being captured (and, in shared mode, seen) while
another name keeps its proxy running. The answer's stopped lists the names whose
session proxy stopped -- not proof their capture ended: a name the main proxy's
local-capture list also matches is still captured there (proxy_status shows that
list). Releasing a simulator does this for you.`,
    inputSchema: strictParams({
      simulator_udid: z.string().optional().describe("Only this simulator's capture."),
      processes: z.array(z.string()).optional().describe("Only these processes."),
    }),
  }, ({ simulator_udid, processes }) => betweenSwitches(async () => {
    try {
      const body: Record<string, unknown> = {};
      if (simulator_udid) body.simulator_udid = simulator_udid;
      if (processes) body.processes = processes;
      const data = await apiRequest("DELETE", "/api/v1/proxy/session-capture", undefined, body);
      forgetCapture(simulator_udid, processes);
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    } catch (e) {
      return { content: [{ type: "text" as const, text: errorText(e) }], isError: true };
    }
  }));
}
