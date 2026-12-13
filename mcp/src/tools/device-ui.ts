import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { apiRequest, apiRequestText } from "../http.js";
import { strictParams, errorText } from "./helpers.js";

export function registerDeviceUITools(server: McpServer): void {
  server.registerTool("get_ui_tree", {
    description: `Get the full accessibility tree (all UI elements) from the current screen. Optionally scope to children of a specific element using children_of.

On a simulator, some bars are listed with no children although their items are on screen -- tab bars, nav bars, toolbars, Safari's Start Page tabs. quern finds those items by hit-testing along the bar, and each carries probed: true. Through sim-bridge they are placed under the bar, and the JSON answer's probing field says what the pass did (candidates, swept, probes, added, capped, timed_out, ms). When it stopped early (capped or timed_out) the answer also carries a warning, in both formats: bars it did not finish may hold items this tree is missing, so a miss there is not an answer. A finished pass is not proof of absence either: it hit-tests every 20 points along a bar, so a control narrower than that can fall between two. Web pages: on an iOS simulator through sim-bridge, the page in Safari, or in a WKWebView in any app, is added under the app, every node carrying web_page: true -- found by hit test, since the tree walk never reaches a page. It is looked for in Safari, in an app where a page was last found, and by a lookup that missed (tap_element, wait_for_element, get_element_state, type_text), not on every read: in another app, the first read of a page leaves it out until a lookup has found it. The web_pages field (a web_pages header line in text) describes the read that made the tree returned -- on a cache hit, the earlier read -- whether it looked (ran) and what it found (reason, probes, pages, added, timed_out, ms); ran false means it did not look, so a page's absence there is no answer. Even a pass that ran to the end is best-effort: a page small enough to fall between its grid points is not seen.

Pass include_raw=true when debugging the platform normalizer itself — e.g., to see whether an Android node carries selected="true" or some other source attribute that didn't make it into our canonical fields. Each element gains an extra_attrs dict of the raw source attributes from the underlying provider (uiautomator2 XML on Android; on a simulator read through sim-bridge, only the Application element, with the process the read came from: front_pid, front_is_springboard and, when known, front_bundle_id). Default false to keep payloads small.\n\nThe response carries "backend": which of quern's UI backends actually did the work ('sim-bridge' or 'idb' on a simulator, 'wda' on a physical iPhone or a simulator after start_driver, 'coredevice' on a physical iPhone whose server reads whole screens without WDA, 'u2' on Android). You do not choose it and normally need not care -- quern probes at start-up and re-probes periodically. It is there for when behaviour surprises you: the simulator backends differ in ways that show up as odd results rather than errors, so "backend" is the first thing to check before assuming the app did something unexpected. When "backend" is 'coredevice', a list row's label is its whole spoken label -- "Wi-Fi, Home" where WDA has "Wi-Fi". tap_element, wait_for_element and get_element_state on that device read the same tree, and take either the whole label or the row's title ("Wi-Fi"); an identifier is still the surest way to name a row.

format: "text" answers the same elements as compact text, a fraction of the JSON's size: a header (udid, backend, interface orientation, element count, and any warning the JSON would carry), a "---" line, then one line per element indented one space per level of nesting -- type, frame as [x,y widthxheight] in the screen's coordinates (points on iOS, pixels on Android), then only what the element has: id, label, value (JSON-quoted), tap=x,y, and the markers disabled and offscreen (offscreen only through WDA). tap is the tree's point for tap_element as the element sits now -- the frame's centre, or 85% across a switch -- not XCTest's hitPoint; on Android, tap_element by exact identifier alone presses the frame's centre through a selector. "interface orientation" is what the screen shows, read on an iOS simulator through sim-bridge; anywhere else it says unknown, with why, and is never a guess. A read with no nesting (backend 'coredevice', mode=flat) is listed flat and says so; elements read by get_web_content, and those found by probing a container through idb, follow the tree under a "not placed" line; through sim-bridge a probed element is placed under its container, and a web page it adds under the app. drop_structural=true (text only) leaves out elements with no label, identifier or value that are neither interactive, a text input nor navigation chrome, and moves their children up. It is a read format: keep calling tap_element by label or identifier.`,
    inputSchema: strictParams({
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
      children_of: z
        .string()
        .optional()
        .describe("Only return children of the element with this identifier or label. On an iPhone on iOS 27+, answered from the accessibility push, which is flat: the elements inside that element's frame (the answer says so)."),
      snapshot_depth: z
        .coerce.number()
        .min(1)
        .max(50)
        .optional()
        .describe("WDA accessibility tree depth (1-50, default 25). Lower = faster but may miss labels. Higher = more detail but may hang on complex screens like maps. Only affects devices served by WDA (a simulator after start_driver, or a physical iPhone); on an iPhone on iOS 27+, passing it sends this read through WDA instead of the accessibility push, so it needs WDA set up."),
      strategy: z
        .enum(["skeleton"])
        .optional()
        .describe("Use 'skeleton' to skip /source timeout on complex screens (maps with many pins). Returns navigation chrome only. Only for devices served by WDA (physical iPhones, or a simulator after start_driver)."),
      source_timeout: z
        .coerce.number()
        .min(1)
        .max(60)
        .optional()
        .describe("Override WDA /source timeout in seconds (default: 3s, 6s for older devices). Use 10-15 for slow screens like feeds/lists on older devices. Only for devices served by WDA (physical iPhones, or a simulator after start_driver)."),
      mode: z
        .enum(["flat"])
        .optional()
        .describe("Use 'flat' to engage the patched idb companion's flat-mode output (idb backend only). Rarely needed: the default path (sim-bridge on Xcode 26+/Apple Silicon, idb elsewhere) already probes hidden tab-bar/nav-bar children. Simulators only."),
      include_raw: z
        .coerce.boolean()
        .optional()
        .describe(
          "Include raw source attributes (extra_attrs) on each element — useful when debugging the normalizer to see what the underlying provider actually emitted. Default false. Android populates extra_attrs on every element; on a simulator read through sim-bridge, the Application element carries the process the read came from (front_pid, front_is_springboard, and front_bundle_id when known). JSON only: refused with format=text."
        ),
      format: z
        .enum(["json", "text"])
        .optional()
        .describe("'json' (default) or 'text': one indented line per element under a header with the interface orientation. See the description."),
      drop_structural: z
        .coerce.boolean()
        .optional()
        .describe("With format='text' only: leave out anonymous containers (no label, identifier or value, and not interactive, a text input or navigation chrome); their children move up a level. Default false."),
      occlusion: z
        .coerce.boolean()
        .optional()
        .describe("Default false. Hit-test each interactive element's tap point and mark it occluded: true with occluded_by ({type, label, identifier}, or \"off_screen\") when something else would take a tap there -- a sheet, the keyboard, a floating search field over a row -- and occluded: false when it would reach the element. An element the check could not tell about has no occluded field, and the answer's occlusion field counts checked, occluded and could_not_check: a missing occluded is not a pass. In format='text' an occluded element's line ends occluded_by=... iOS simulators read through the accessibility tree only; elsewhere nothing is checked and occlusion.note says so. Costs a hit-test an element: measured on an iOS 27.2 simulator, Settings' 13 took about 3 s, where a plain read takes 0.15 s, so ask for it when you need it, not on every read."),
    }),
  }, async ({ udid, children_of, snapshot_depth, strategy, source_timeout, mode, include_raw, format, drop_structural, occlusion }) => {
    try {
      const params: Record<string, string> = {};
      if (udid) params.udid = udid;
      if (children_of) params.children_of = children_of;
      if (snapshot_depth !== undefined) params.snapshot_depth = String(snapshot_depth);
      if (strategy) params.strategy = strategy;
      if (source_timeout !== undefined) params.source_timeout = String(source_timeout);
      if (mode) params.mode = mode;
      if (include_raw) params.include_raw = "true";
      if (format) params.format = format;
      if (drop_structural) params.drop_structural = "true";
      if (occlusion) params.occlusion = "true";
      if (format === "text") {
        // As it came: a JSON string of it would escape every newline and
        // quote, and give back much of what the format saves.
        const text = await apiRequestText("GET", "/api/v1/device/ui", params);
        return { content: [{ type: "text" as const, text }] };
      }
      const data = await apiRequest("GET", "/api/v1/device/ui", params);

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

  server.registerTool("get_element_state", {
    description: `Get a single element's state without fetching the entire UI tree. More efficient than get_ui_tree when you only need to check one element. Returns the element with its current state (enabled, value, etc.). If multiple elements match, returns the first with a match_count field. On a physical iPhone on iOS 27+, read without WDA by default, the element is looked up in the tree the device pushes (backend 'coredevice'), which holds what VoiceOver can reach and gives a list row one merged label -- "Wi-Fi, Home" where WDA has a "Wi-Fi" button. An exact label then also matches a row's title, the text before its first ", ", and the answer says matched_via: "merged_label"; prefer identifier for such rows. A miss there is a miss as VoiceOver sees the screen; pass snapshot_depth to look through WDA instead. If the read crashes the app -- an iOS 27 bug in UIKit's accessibility code, hitting some UIKit apps on a screen reached through a tab bar's More list -- the lookup fails rather than answering from the screen the crash left. On an iOS simulator through sim-bridge, a miss is looked for in the web pages on screen (Safari, or a WKWebView in an app), and a miss after a page search that ran out of time says so in its error: the element was not shown absent.`,
    inputSchema: strictParams({
      label: z
        .string()
        .optional()
        .describe("Element label — exact match (case-insensitive). Mutually exclusive with label_contains and label_prefix."),
      label_contains: z
        .string()
        .optional()
        .describe("Substring to search for in element labels (case-insensitive). Mutually exclusive with label and label_prefix."),
      label_prefix: z
        .string()
        .optional()
        .describe("Prefix to match at the start of element labels (case-insensitive). Mutually exclusive with label and label_contains."),
      identifier: z
        .string()
        .optional()
        .describe("Element identifier (case-sensitive)"),
      element_type: z
        .string()
        .optional()
        .describe("Element type to narrow results (e.g., 'Button', 'TextField'). Matched against `type`, across backends: with a label or identifier, a type also finds the same element under the name the other backend uses (RadioButton finds the Button WDA reports for a tab item; with an identifier, Button also finds a Cell). Exact matches win, and an equivalence is reported as matched_via. Type alone matches exactly. For an XCUITest selector use xcui_type, present while WDA serves the device (start_driver)."),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
      source_timeout: z
        .coerce.number()
        .min(1)
        .max(60)
        .optional()
        .describe("Seconds to allow a WDA read (a physical device, or a simulator after start_driver). A screen with a long list can take longer than the default to read through WDA; the response then comes from a partial fallback, and an element that is there can be reported missing."),
      snapshot_depth: z
        .coerce.number()
        .int()
        .min(1)
        .max(50)
        .optional()
        .describe("WDA snapshot depth for this read (a physical iPhone, or a simulator after start_driver; on an iPhone on iOS 27+, passing it sends the read through WDA instead of the accessibility push, so it needs WDA set up). Default 12: tab bars, controls and list rows are within it, and on a long list it reads ~9x faster than the full walk (34.5s vs 3.9s measured on an iPhone 11). A miss looks once more at the full depth (25), even when you pass a depth below it (see deepen); a not-found answer says how deep it looked."),
      deepen: z
        .boolean()
        .optional()
        .describe("Through WDA, a miss at snapshot_depth looks once more at the full depth -- bounded, and only after a quick shallow read -- so the depth you pass is a floor, not a ceiling (#494). Default true. Pass false for a read at exactly snapshot_depth: diagnostics, or checking that an element is NOT within a depth."),
    }),
  }, async ({ label, label_contains, label_prefix, identifier, element_type, udid, source_timeout, snapshot_depth, deepen }) => {
    try {
      const data = await apiRequest("GET", "/api/v1/device/ui/element", {
        label,
        label_contains,
        label_prefix,
        identifier,
        type: element_type,
        udid,
        source_timeout,
        snapshot_depth,
        deepen,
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

  server.registerTool("wait_for_element", {
    description: `Wait for an element to satisfy a condition (server-side polling). Eliminates client-side retry loops and reduces API round-trips. Always returns with matched:true/false - timeouts are not errors. When more than one element matches, the first in tree order is the one judged -- except a visible wait on an iOS simulator read through the accessibility tree (not one WDA serves after start_driver), which judges the first a tap would reach -- and the answer carries match_count, as get_element_state's does: check it before trusting the match, since a copy behind an overlay can be the first. It counts the read the wait judged: on a simulator that is usually a read that skips probing tab bars and toolbars, so a tab or toolbar item with the same label is not counted; when the wait probes again (a miss, a held web overlay, or a match of an equivalent type) the probed read is judged and counts it. A poll that still misses looks once more in the web pages on screen, so an element on a page (Safari, or a WKWebView in an app) is usually found. That look is best-effort: it hit-tests a coarse grid of points, so a page small enough to fall between them is not seen, and it has a 2-second limit. A look that ran out of time is run again, and a not_exists wait does not pass on a poll whose look ran out of time (the timed-out answer then carries web_pages_note); but a page the grid missed can still let a not_exists wait pass while an element on it is on screen. The page search needs sim-bridge: a simulator read through idb has none, so there a not_exists wait can pass while a page element is on screen -- use get_web_content to check a page. A simulator screen that cannot be read yet -- SpringBoard still starting after a boot -- is waited through within the timeout, never read as the element being absent; one that never becomes readable is an error saying why. On a physical iPhone on iOS 27+, read without WDA by default, the element is looked up in the tree the device pushes (backend 'coredevice'), which holds what VoiceOver can reach and gives a list row one merged label -- "Wi-Fi, Home" where WDA has a "Wi-Fi" button. An exact label then also matches a row's title, the text before its first ", ", and the answer says matched_via: "merged_label"; prefer identifier for such rows. A miss there is a miss as VoiceOver sees the screen; pass snapshot_depth to look through WDA instead. If the read crashes the app -- an iOS 27 bug in UIKit's accessibility code, hitting some UIKit apps on a screen reached through a tab bar's More list -- the lookup fails rather than answering from the screen the crash left. With a knowledge base loaded, a timeout on a screen your last tap_element was documented to leave carries \`previous_tap\`: that tap probably did not register. Otherwise, a timeout on a screen that still looks exactly as it did before your last tap_element carries \`screen_unchanged_since_tap\`. Supports conditions: exists, not_exists, visible, enabled, disabled, value_equals, value_contains. On a timeout the response carries screen_context, and with landmarks loaded that names the screen you are actually on (identified_as, confidence) -- a timeout is exactly when that is worth knowing, so you do not have to ask separately. It also carries "backend", naming which of quern's UI backends did the reads ('sim-bridge' or 'idb' on a simulator, 'wda' on a physical iPhone or a simulator after start_driver, 'coredevice' on a physical iPhone whose server reads whole screens without WDA, 'u2' on Android) -- for the same reason: an element that never appeared is the kind of odd-but-not-error result where the next question is what was driving the device.`,
    inputSchema: strictParams({
      label: z
        .string()
        .optional()
        .describe("Element label — exact match (case-insensitive). Mutually exclusive with label_contains and label_prefix."),
      label_contains: z
        .string()
        .optional()
        .describe("Substring to search for in element labels (case-insensitive). Mutually exclusive with label and label_prefix."),
      label_prefix: z
        .string()
        .optional()
        .describe("Prefix to match at the start of element labels (case-insensitive). Mutually exclusive with label and label_contains."),
      identifier: z
        .string()
        .optional()
        .describe("Element identifier (case-sensitive)"),
      element_type: z
        .string()
        .optional()
        .describe("Element type to narrow results (e.g., 'Button', 'TextField'). Matched against `type`, across backends: with a label or identifier, a type also finds the same element under the name the other backend uses (RadioButton finds the Button WDA reports for a tab item; with an identifier, Button also finds a Cell). Exact matches win, and an equivalence is reported as matched_via. Type alone matches exactly. For an XCUITest selector use xcui_type, present while WDA serves the device (start_driver)."),
      condition: z
        .enum([
          "exists",
          "not_exists",
          "visible",
          "enabled",
          "disabled",
          "value_equals",
          "value_contains",
        ])
        .describe("Condition to wait for. visible: found, with a frame, and on an iOS simulator read through the accessibility tree (not one WDA serves after start_driver) not covered or off screen -- the first few matches are hit-tested in tree order, the first a tap would reach is the one matched, and a timed-out answer's last_state carries occluded_by for a covered one (#816). A hit-test that cannot tell counts as visible. Elsewhere, WDA-served simulators included, visible is found with a frame. Each match checked costs about a quarter-second a poll."),
      value: z
        .string()
        .optional()
        .describe("Required for value_equals and value_contains conditions"),
      timeout: z
        .coerce.number()
        .default(10)
        .describe("Max wait time in seconds (default 10, max 60)"),
      interval: z
        .coerce.number()
        .default(0.5)
        .describe("Poll interval in seconds (default 0.5)"),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
      mode: z
        .enum(["flat"])
        .optional()
        .describe("Use 'flat' to engage the patched idb companion's flat-mode output (idb backend only). Rarely needed now — the default path probes hidden tab-bar/nav-bar children automatically. Simulators only."),
      snapshot_depth: z
        .coerce.number()
        .int()
        .min(1)
        .max(50)
        .optional()
        .describe("WDA snapshot depth for this read (a physical iPhone, or a simulator after start_driver; on an iPhone on iOS 27+, passing it sends the read through WDA instead of the accessibility push, so it needs WDA set up). Default 12: tab bars, controls and list rows are within it, and on a long list it reads ~9x faster than the full walk (34.5s vs 3.9s measured on an iPhone 11). A miss looks once more at the full depth (25), even when you pass a depth below it (see deepen); a not-found answer says how deep it looked."),
      deepen: z
        .boolean()
        .optional()
        .describe("Through WDA, a miss at snapshot_depth looks once more at the full depth -- bounded, and only after a quick shallow read -- so the depth you pass is a floor, not a ceiling (#494). Default true. Pass false for a read at exactly snapshot_depth: diagnostics, or checking that an element is NOT within a depth."),
    }),
  }, async ({
    label,
    label_contains,
    label_prefix,
    identifier,
    element_type,
    condition,
    value,
    timeout,
    interval,
    udid,
    mode,
    snapshot_depth, deepen,
  }) => {
    try {
      const body: Record<string, unknown> = {
        condition,
        timeout,
        interval,
      };

      if (label !== undefined) body.label = label;
      if (label_contains !== undefined) body.label_contains = label_contains;
      if (label_prefix !== undefined) body.label_prefix = label_prefix;
      if (identifier !== undefined) body.identifier = identifier;
      if (element_type !== undefined) body.type = element_type;
      if (value !== undefined) body.value = value;
      if (mode !== undefined) body.mode = mode;
      if (udid !== undefined) body.udid = udid;
      if (snapshot_depth !== undefined) body.snapshot_depth = snapshot_depth;
      if (deepen !== undefined) body.deepen = deepen;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/ui/wait-for-element",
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

  server.registerTool("get_screen_summary", {
    description: `Get an LLM-optimized text description of the current screen, including interactive elements and their locations. Uses smart truncation with prioritization (buttons with identifiers > form inputs > generic buttons > static text). Navigation chrome (tab bars, nav bars) is always included regardless of limit.

This is the recommended first step before interacting with UI. Use this to discover element labels and identifiers, then use tap_element to tap by name instead of coordinates.\n\nWhen the screen has controls with no name for a screen reader, or touch targets under 44 pt (iOS) or 48 dp (Android), the response carries an "accessibility" field listing a few of each, with a note. On Android, when the screen's density can't be read, the field is there with sizes_checked: false even when nothing else is found. Otherwise a clean screen adds nothing. No check runs on a partial read -- strategy "skeleton", or a read whose tree timed out -- nor is one reported when the check itself fails (the read still answers), so there a missing field is not a pass. Confirm each finding on a screenshot before reporting it (quern://guide/ui/accessibility).\n\nNot everything on the screen is the app's. An interactive element that is the system's carries from: "keyboard" or from: "system" (the app's own carry no from), and a "system_ui" field says when the keyboard is up, when a system alert is in front (its title and buttons: answer it before going on), or, on a simulator, when SpringBoard is in front instead of an app. Don't report the system's UI as the app's bug. Marked on simulators and Android; on a physical iPhone or through WDA only the keyboard can be marked, so a missing from there proves nothing (quern://guide/ui/system-ui).\n\nThe response carries "backend": which of quern's UI backends actually did the work ('sim-bridge' or 'idb' on a simulator, 'wda' on a physical iPhone or a simulator after start_driver, 'coredevice' on a physical iPhone whose server reads whole screens without WDA, 'u2' on Android). You do not choose it and normally need not care -- quern probes at start-up and re-probes periodically. It is there for when behaviour surprises you: the simulator backends differ in ways that show up as odd results rather than errors, so "backend" is the first thing to check before assuming the app did something unexpected. When "backend" is 'coredevice', a list row's label is its whole spoken label -- "Wi-Fi, Home" where WDA has "Wi-Fi". tap_element, wait_for_element and get_element_state on that device read the same tree, and take either the whole label or the row's title ("Wi-Fi"); an identifier is still the surest way to name a row.`,
    inputSchema: strictParams({
      max_elements: z
        .coerce.number()
        .default(20)
        .describe("Maximum interactive elements to include (0 = unlimited, default 20)"),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
      snapshot_depth: z
        .coerce.number()
        .min(1)
        .max(50)
        .optional()
        .describe("WDA accessibility tree depth (1-50, default 25). Lower = faster but may miss labels. Higher = more detail but may hang on complex screens like maps. Only affects devices served by WDA (a simulator after start_driver, or a physical iPhone); on an iPhone on iOS 27+, passing it sends this read through WDA instead of the accessibility push, so it needs WDA set up."),
      strategy: z
        .enum(["skeleton"])
        .optional()
        .describe("Use 'skeleton' to skip /source timeout on complex screens (maps with many pins). Returns navigation chrome only. Only for devices served by WDA (physical iPhones, or a simulator after start_driver)."),
      source_timeout: z
        .coerce.number()
        .min(1)
        .max(60)
        .optional()
        .describe("Override WDA /source timeout in seconds (default: 3s, 6s for older devices). Use 10-15 for slow screens like feeds/lists on older devices. Only for devices served by WDA (physical iPhones, or a simulator after start_driver)."),
      mode: z
        .enum(["flat"])
        .optional()
        .describe("Use 'flat' to engage the patched idb companion's flat-mode output (idb backend only). Rarely needed: the default path (sim-bridge on Xcode 26+/Apple Silicon, idb elsewhere) already probes hidden tab-bar/nav-bar children. Simulators only."),
      identify: z
        .boolean()
        .optional()
        .describe("Match screen against loaded landmarks. Adds identified_as and confidence fields to the response, and, when there was nothing to match against, identify_error and an identify_hint saying what to load or build."),
    }),
  }, async ({ max_elements, udid, snapshot_depth, strategy, source_timeout, mode, identify }) => {
    try {
      const data = await apiRequest("GET", "/api/v1/device/screen-summary", {
        max_elements,
        udid,
        snapshot_depth,
        strategy,
        source_timeout,
        mode,
        identify,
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

  server.registerTool("restore_simulator_input", {
    description: `Take a simulator's touch, button and keyboard services back from Xcode 27's Device Hub, when taps and keystrokes are being accepted but nothing on screen changes.

Xcode 27 attaches a guest HID daemon to every booted simulator, and the guest answers by disconnecting the legacy input services quern drives. Every tap, swipe, keystroke and button press is then accepted and discarded, while reads, screenshots and app launches keep working — so the device looks healthy and the screen simply never changes. The keyboard is lost whenever the daemon has attached; touch and buttons depend on the boot order, so typing can fail while tapping still works.

RESTARTS SPRINGBOARD: apps running on the simulator are killed, and the device returns to its home screen in a few seconds. Nothing is reinstalled and the simulator does not reboot.

Not needed for a simulator quern booted itself — that path restores the services before anything is running. Use this for a simulator that was already booted, typically one booted while Xcode or its Device Hub was open.`,
    inputSchema: strictParams({
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ udid }) => {
    try {
      const body: Record<string, unknown> = {};
      if (udid) body.udid = udid;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/ui/restore-input",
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

  server.registerTool("set_hinge", {
    description: `Fold, unfold or turn a foldable simulator (iPhone Duo, Xcode 27.1+), as Device Hub does.

Poses: closed (0 degrees; the cover is lit), open (130; the inner panel is lit, in landscape) and flat (180). Or give any angle from 0 to 180. Either is swept over duration seconds (0.8 by default; 0 sets it at once) from the angle the hinge reads now. orientation is the physical orientation as Device Hub's picker names it (portrait, pud, landscape-left, landscape-right), applied after any move; unfolded, portrait gives the inner panel's landscape interface.

The response reports lit_panel, the panel that actually lit, with its screen_id, orientation and size in points, plus angle as read back. Which panel SpringBoard lights depends on how the hinge moved, not only where it stopped, so a pose whose panel did not light carries a warning. Afterwards tap_element, get_ui_tree and take_screenshot all follow the lit panel.

A 400 on any other device. After a fold, quern waits for the screen to settle before the next tap, as it does after any action.`,
    inputSchema: strictParams({
      pose: z
        .enum(["closed", "open", "flat"])
        .optional()
        .describe("closed (0), open (130) or flat (180) degrees. Give this or angle."),
      angle: z.coerce
        .number()
        .min(0)
        .max(180)
        .optional()
        .describe("A hinge angle in degrees, instead of a pose."),
      duration: z.coerce
        .number()
        .min(0)
        .max(5)
        .optional()
        .describe("Seconds to sweep over (default 0.8; 0 sets it at once)."),
      orientation: z
        .enum(["portrait", "pud", "landscape-left", "landscape-right"])
        .optional()
        .describe("Physical orientation, applied after any move."),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ pose, angle, duration, orientation, udid }) => {
    try {
      const body: Record<string, unknown> = {};
      if (udid) body.udid = udid;
      if (pose !== undefined) body.pose = pose;
      if (angle !== undefined) body.angle = angle;
      if (duration !== undefined) body.duration = duration;
      if (orientation !== undefined) body.orientation = orientation;
      const data = await apiRequest("POST", "/api/v1/device/hinge", undefined, body);
      return {
        content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }],
      };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("set_orientation", {
    description: `Turn an iOS simulator to portrait, pud (portrait upside down), landscape-left, landscape-right, face-up or face-down, for landscape layouts. The names are devicectl's: landscape-left is its landscapeLeft. Turned with devicectl (Xcode 27.2+), else with the event Simulator.app's Rotate sends; turned_with says which. face-up and face-down need devicectl, and leave the interface as it was.

The device turns; the app in front decides whether its interface follows. So the response reads the interface back: interface_orientation is what the screen shows now, and a note says when the app did not follow (the iPhone home screen, and many apps, are portrait only). On Xcode 27 and later, tap, tap_element, swipe, get_ui_tree and take_screenshot then all work in the turned interface's points.

On an iPhone Duo this is set_hinge with that orientation, and answers as set_hinge does. A 400 on a physical iPhone or an Android device.`,
    inputSchema: strictParams({
      orientation: z
        .enum(["portrait", "pud", "landscape-left", "landscape-right", "face-up", "face-down"])
        .describe("How the device is held, as devicectl names it."),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ orientation, udid }) => {
    try {
      const body: Record<string, unknown> = { orientation };
      if (udid) body.udid = udid;
      const data = await apiRequest("POST", "/api/v1/device/orientation", undefined, body);
      return {
        content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }],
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

  server.registerTool("set_standby", {
    description: `Show or hide StandBy on an iOS simulator: the full-screen clock, widgets and photos an iPhone shows on its side while charging. For testing a widget's or a Live Activity's StandBy presentation without a phone on a stand.

StandBy presents only on the lock screen, so showing it on an unlocked simulator locks it first (with press_button LOCK) and says so in arranged and note: the app in front goes to the background. It turns itself to landscape. The first time, Apple's "Welcome to StandBy" screen comes first; tap Continue (tap_element) to reach StandBy itself.

The response's standby is the state the simulator reports (showing, hidden or unavailable), with standby_before. Needs a booted iPhone simulator and Xcode 27.2's devicectl; one that cannot show it (an iPad, a shut-down simulator, or a runtime without StandBy) answers 400. A 400 on a physical iPhone or an Android device too.`,
    inputSchema: strictParams({
      show: z.boolean().describe("true to show StandBy, false to hide it."),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ show, udid }) => {
    try {
      const body: Record<string, unknown> = { show };
      if (udid) body.udid = udid;
      const data = await apiRequest("POST", "/api/v1/device/standby", undefined, body);
      return {
        content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }],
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

  server.registerTool("get_standby", {
    description: `StandBy's state on an iOS simulator: showing, hidden (it could show: the simulator is on its lock screen) or unavailable (it is not on its lock screen). Needs a booted iPhone simulator and Xcode 27.2's devicectl.`,
    inputSchema: strictParams({
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ udid }) => {
    try {
      const params: Record<string, string> = {};
      if (udid) params.udid = udid;
      const data = await apiRequest("GET", "/api/v1/device/standby", params);
      return {
        content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }],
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

  server.registerTool("get_hinge", {
    description: `Read a foldable simulator's hinge angle and which panel is lit (iPhone Duo, Xcode 27.1+). lit_panel gives the screen_id, orientation and size in points of the panel taps and reads go to. angle is null when the guest gives no reading, which happens after SpringBoard restarts until the hinge next moves. A 400 on any other device.`,
    inputSchema: strictParams({
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ udid }) => {
    try {
      const params: Record<string, string> = {};
      if (udid) params.udid = udid;
      const data = await apiRequest("GET", "/api/v1/device/hinge", params);
      return {
        content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }],
      };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });

  server.registerTool("tap", {
    description: `Tap at specific screen coordinates on the simulator.

PREFER tap_element over this tool. Use get_screen_summary to find element labels/identifiers, then tap_element to tap by name. Only use coordinate tap as a last resort when tap_element cannot find the element. On an iOS simulator the response carries landed_on: what a hit-test found at the point just before the tap (a bar, a menu, the element you meant), and a tap moments after another action waits for the screen to stop moving (waited_for_settle_ms). On a physical iPhone whose server drives it over CoreDevice, the response's input says what delivered the tap: 'coredevice', or 'wda' for one it could not send that way (a turned screen, no tunnel).

If coordinate taps are not landing on the expected element, use take_annotated_screenshot to see exact element bounding boxes overlaid on the screen. Read the element's position as a fraction of the screen (e.g. iPhone 12: 390×844 pt, iPhone 15 Pro: 393×852 pt) to calculate correct tap coordinates, then retry.`,
    inputSchema: strictParams({
      x: z.coerce.number().describe("X coordinate"),
      y: z.coerce.number().describe("Y coordinate"),
      skip_settle: z
        .boolean()
        .optional()
        .describe("Do not wait for the screen to settle after a recent action (iOS simulators). For a screen that never stops moving -- a pulsing location dot, a spinner."),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
      duration: z
        .coerce.number()
        .finite()
        .positive()
        .max(10)
        .optional()
        .describe("Hold the touch this many seconds: a long press, for context menus, drag handles and press-and-hold controls. Omit for an ordinary tap. 1.0 clears the long-press threshold on iOS (0.5s) and Android (~0.4s)."),
      verify_changed: z
        .boolean()
        .optional()
        .describe("Default false. Answer on this tap whether it changed the screen: a frame before the tap and one 1 s after, compared near-exactly. The answer carries screen_changed -- true, false, or null when a frame could not be taken (never read null as false) -- and screen_change with the measured fraction, and a note when false: the tap probably did not register, or hit something that does nothing. Costs ~1.1 s per tap. Use it where a tap must navigate or open something, especially on a physical iPhone, where nothing else checks where a tap landed. A tap meant to change nothing also reads false."),
    }),
  }, async ({ x, y, udid, duration, skip_settle, verify_changed }) => {
    try {
      const body: Record<string, unknown> = { x, y };
      if (udid) body.udid = udid;
      if (duration !== undefined) body.duration = duration;
      if (skip_settle !== undefined) body.skip_settle = skip_settle;
      if (verify_changed !== undefined) body.verify_changed = verify_changed;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/ui/tap",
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

  server.registerTool("tap_element", {
    description: `Find a UI element by label or accessibility identifier and tap its center. Returns "ambiguous" with match list if multiple elements match — use element_type (e.g., "Button", "TextField", "StaticText") to narrow results. On an iOS simulator read through the accessibility tree (not one WDA serves after start_driver), several matches (up to six) are hit-tested first: when exactly one is not shown to be covered or off screen it is tapped and excluded_occluded lists the others with what covers each -- a match the hit-test could not tell about stays eligible, so the one tapped may be unconfirmed rather than shown clear; if it moves before the tap, the moved matches are hit-tested again, and when they cannot say which it is the answer is ambiguous (or not_found when none can be reached) and nothing is tapped; otherwise each listed match carries occluded (and occluded_by) where it could be checked (#816).

This is the PREFERRED way to tap UI elements. Use get_screen_summary first to discover element labels/identifiers, then use this tool. On an iOS simulator it confirms what the tap will land on before tapping: if another element is in the way (a row scrolled under the navigation bar, a field under a menu or keyboard) or the element is off screen, it does not tap and answers 409 with status "obstructed", reason "covered" (with covered_by) or "off_screen", and a detail saying what to do -- usually scroll_to_element or dismissing what is on top. A tap moments after another action first waits for the screen to stop moving (waited_for_settle_ms), since a transition still running swallows taps; on Android's fast path it instead confirms the target itself has stopped moving (waited_for_rest_ms). On either platform a target still moving is tapped where it was last read, with target_moving: true and a warning -- or, on an iOS simulator, refused as obstructed with reason \"moving\" when it has moved off its point. skip_stability_check skips either wait. On an iOS simulator read through sim-bridge, an element on a web page (Safari, or a WKWebView in an app) is found by label like any other: a lookup that misses looks once more in the pages on screen, and a miss after a page search that ran out of time, retry included, carries web_pages_note: the element was not shown absent, so look again. Through idb there is no page search, so use get_web_content for a page. In Safari, a page element in the tree (web_page: true) under the toolbar or the status bar is refused as obstructed, covered_by "Safari's toolbar" (or "the status bar"): Safari draws the page beneath them and they take its touches, while the hit-test sees through to the page. For a page element near them the page is asked where it shows, through the Web Inspector (about 0.5 s, 2-3 s the first time); when it cannot say, or the screen cannot be read to find Safari's bars, the tap goes ahead with landing_unchecked: true and a warning; check whether it acted (a request sent, a value changed, not only the screen) before tapping again. An element read by get_web_content is tapped without this check. A miss may carry web_content_hint, which suggests get_web_content: it reads the DOM through the Web Inspector, and finds what the accessibility tree does not name. On a physical iPhone read without WDA (backend 'coredevice'), the tree lists an overlay's rows and the rows hidden beneath it -- a search, sheet or menu -- and the phone's hit-test calls both reachable, so neither is refused. When another control crosses the target at its point, the tap goes ahead and the answer carries shares_point_with, screen_changed and a warning: screen_changed false means the overlay may have taken the tap: read the screen before tapping again, since a tap can take effect without the screen showing it. A target behind an overlay's empty area has nothing to cross it, and is answered plain ok -- pass verify_changed when a tap there matters. Avoid using coordinate-based tap unless this tool cannot find the element.

Success and not-found responses both carry "backend", naming which of quern's UI backends did the work ('sim-bridge' or 'idb' on a simulator, 'wda' on a physical iPhone or a simulator after start_driver, 'coredevice' on a physical iPhone whose server reads it without WDA, 'u2' on Android). With scroll_to_find this runs the same held-swipe sweep as scroll_to_element, where the two simulator backends differ, so it is worth checking before concluding the element is absent. On a physical iPhone on iOS 27+, read without WDA by default, the element is looked up in the tree the device pushes (backend 'coredevice'), which holds what VoiceOver can reach and gives a list row one merged label -- "Wi-Fi, Home" where WDA has a "Wi-Fi" button. An exact label then also matches a row's title, the text before its first ", ", and the answer says matched_via: "merged_label"; prefer identifier for such rows. A miss there is a miss as VoiceOver sees the screen; pass snapshot_depth to look through WDA instead. If the read crashes the app -- an iOS 27 bug in UIKit's accessibility code, hitting some UIKit apps on a screen reached through a tab bar's More list -- the lookup fails rather than answering from the screen the crash left.

Label matching modes (mutually exclusive — use only one):
- label: exact match (case-insensitive)
- label_contains: substring match (case-insensitive) — useful for elements with long, dynamic labels
- label_prefix: prefix match (case-insensitive) — useful when the label starts with a stable string but has variable content after

When a sweep runs — because you passed scroll_to_find, or (on iOS) the screen is recorded as scrollable, or (on Android) you did not pass false — an absent target is swept for, which can take a while. Abandoning the call stops that: if your client times out and disconnects, the server stops driving the device instead of sweeping on for a caller that has gone, so the device is free for your next call.`,
    inputSchema: strictParams({
      label: z
        .string()
        .optional()
        .describe("Element label text — exact match (case-insensitive). Mutually exclusive with label_contains and label_prefix."),
      label_contains: z
        .string()
        .optional()
        .describe("Substring to search for in element labels (case-insensitive). Mutually exclusive with label and label_prefix."),
      label_prefix: z
        .string()
        .optional()
        .describe("Prefix to match at the start of element labels (case-insensitive). Mutually exclusive with label and label_contains."),
      identifier: z
        .string()
        .optional()
        .describe("Accessibility identifier to search for"),
      skip_stability_check: z
        .boolean()
        .optional()
        .describe("Skip the wait for a moving element or screen to stop before tapping. For a screen that never stops moving -- a pulsing location dot, a spinner -- where every wait would run to its timeout."),
      element_type: z
        .string()
        .optional()
        .describe('Element type to filter by (e.g. "Button", "TextField"). Matched against `type`, across backends: alongside a label or identifier, a type also finds the same element under the name the other backend uses (RadioButton finds the Button WDA reports for a tab item; with an identifier, Button also finds a Cell). Exact matches win, and an equivalence is reported as matched_via on the response. For an XCUITest selector use xcui_type, present while WDA serves the device (start_driver).'),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
      source_timeout: z
        .coerce.number()
        .min(1)
        .max(60)
        .optional()
        .describe("Override WDA /source timeout in seconds. Use 10-15 for slow screens on older devices. Only for devices served by WDA (physical iPhones, or a simulator after start_driver)."),
      value: z
        .string()
        .optional()
        .describe('For switches/toggles: desired value ("1" = on, "0" = off). Checks current state first and skips the tap if already set. Returns status "already_set" if no tap was needed.'),
      scroll_to_find: z
        .boolean()
        .optional()
        .describe("If the element isn't in the current view, scroll it into view (the same swipe loop as scroll_to_element) and then tap. On iOS, leave unset and quern decides from the knowledge base: it sweeps only on a screen recorded as `scrollable: true`, and otherwise fails fast. On Android unset still sweeps — the selector path scrolls without consulting the knowledge base, which is unchanged behaviour. Pass true to force the sweep on an unrecorded screen, false to never sweep. On iOS the default was previously true, which swept screens that cannot scroll at all — two real gestures, the second of them the pull-to-refresh and sheet-dismiss drag. Note the cost of forcing it on: an element that does not exist is indistinguishable from one merely off-screen, so the search sweeps the whole list before giving up, which on a long list or a physical device can take a minute and reads like a hung server. The not_found response carries a `scroll` object saying which of these happened and whether the screen was touched (on Android also `ends`, the directions found at their end, `no_progress` when the screen did not scroll at all, and `timed_out` with `deadline_s` when the sweep stopped at its 120 s deadline before it had looked everywhere -- a miss that is not a completed search), and -- with landmarks loaded -- names the screen you are actually on under screen_context.identified_as. It is omitted when the full-tree read failed, because identifying against a partial tree names a screen confidently and wrongly."),
      include_screen_context: z
        .boolean()
        .default(false)
        .describe("Include a screen summary in the response after the tap completes. Useful for verifying navigation. With landmarks loaded it also tries to identify the screen you landed on, so you do not need a follow-up get_screen_summary?identify=true: confidence is 'exact', 'ambiguous' (candidates lists them) or 'none', and identified_as is null when nothing matched. Nothing is added when no landmarks are loaded. The summary carries \"backend\", naming which of quern's UI backends read the screen ('sim-bridge' or 'idb' on a simulator, 'wda' on a physical iPhone or a simulator after start_driver, 'coredevice' on a physical iPhone whose server reads whole screens without WDA, 'u2' on Android) -- worth checking if the screen you landed on is not the one you expected. A summary that could not be read within 25 s, or at all, comes back as an error field saying why; the action itself was still done."),
      capture_screenshots: z
        .boolean()
        .default(false)
        .describe("Capture before/after screenshots around the tap. Returns file paths in screenshots.before and screenshots.after."),
      snapshot_depth: z
        .coerce.number()
        .int()
        .min(1)
        .max(50)
        .optional()
        .describe("WDA snapshot depth for this read (a physical iPhone, or a simulator after start_driver; on an iPhone on iOS 27+, passing it sends the read through WDA instead of the accessibility push, so it needs WDA set up). Default 12: tab bars, controls and list rows are within it, and on a long list it reads ~9x faster than the full walk (34.5s vs 3.9s measured on an iPhone 11). A miss looks once more at the full depth (25), even when you pass a depth below it (see deepen); a not-found answer says how deep it looked."),
      deepen: z
        .boolean()
        .optional()
        .describe("Through WDA, a miss at snapshot_depth looks once more at the full depth -- bounded, and only after a quick shallow read -- so the depth you pass is a floor, not a ceiling (#494). Default true. Pass false for a read at exactly snapshot_depth: diagnostics, or checking that an element is NOT within a depth."),
      verify_navigation: z
        .boolean()
        .optional()
        .describe("Default false. Check at the tap that a documented navigation arrived: when a loaded knowledge base documents this tap as a leads_to edge from the screen you are on, the tap waits for the screen it leads to and reports `navigation`: {expected, from, arrived, waited_ms}. arrived: false means the tap was delivered (status stays ok) but the screen did not change as documented -- `on` names where you are, and a top-level `warning` says so; check the screen before acting, and repeat the tap only if repeating it is harmless (not for a submit, purchase or send: the screen may simply be slow). arrived: null means it could not tell (reason says why), which is not a miss. Costs a screen read before the tap and one or more after: a few hundred ms on a WDA simulator or Android, 1.5-2s on an iPhone or sim-bridge. Without it, a documented tap that did not register is reported for free as `previous_tap` on your next tap_element miss or wait_for_element timeout."),
      note_unchanged: z
        .boolean()
        .optional()
        .describe("Default true. A frame of the screen is captured before the tap, so that if your next tap_element misses or wait_for_element times out -- at least a second later, with no screen change through quern in between -- on a screen that looks exactly the same, the miss carries `screen_unchanged_since_tap` (no knowledge base needed): the tap probably did not register. Animated screens read as changed and get no note. Costs one capture per tap -- ~90ms on a simulator, ~60ms on Android, ~200ms on an iPhone. Pass false in a speed-sensitive loop."),
      verify_changed: z
        .boolean()
        .optional()
        .describe("Default false. Answer on this tap whether it changed the screen: a frame before the tap and one 1 s after, compared near-exactly. The answer carries screen_changed -- true, false, or null when a frame could not be taken (never read null as false) -- and screen_change with the measured fraction, and a note when false: the tap probably did not register, or hit something that does nothing. Costs ~1.1 s per tap. Use it where a tap must navigate or open something, especially on a physical iPhone, where nothing else checks where a tap landed. A tap meant to change nothing also reads false."),
      navigation_timeout: z
        .coerce.number()
        .positive()
        .max(60)
        .optional()
        .describe("Seconds the navigation check waits for the documented screen (default: the edge's own timeout: in the knowledge base, else 3). Raise it for a screen that is slow to arrive, such as one that waits on the network, so a slow arrival is not reported as a miss."),
      settle_delay: z
        .coerce.number()
        .min(0)
        .max(10)
        .optional()
        .describe("Seconds to wait before capturing after screenshot/screen context (default 1.0). Increase for slow devices or complex transitions."),
      duration: z
        .coerce.number()
        .finite()
        .positive()
        .max(10)
        .optional()
        .describe("Hold the touch this many seconds: a long press, for context menus, drag handles and press-and-hold controls. Omit for an ordinary tap. 1.0 clears the long-press threshold on iOS (0.5s) and Android (~0.4s)."),
    }),
  }, async ({ label, label_contains, label_prefix, identifier, element_type, udid, source_timeout, value, scroll_to_find, include_screen_context, capture_screenshots, settle_delay, snapshot_depth, deepen, verify_navigation, navigation_timeout, note_unchanged, verify_changed, duration, skip_stability_check }) => {
    try {
      const body: Record<string, unknown> = {};
      if (duration !== undefined) body.duration = duration;
      if (skip_stability_check !== undefined) body.skip_stability_check = skip_stability_check;
      if (label) body.label = label;
      if (label_contains) body.label_contains = label_contains;
      if (label_prefix) body.label_prefix = label_prefix;
      if (identifier) body.identifier = identifier;
      if (element_type) body.element_type = element_type;
      if (udid) body.udid = udid;
      if (source_timeout) body.source_timeout = source_timeout;
      if (value !== undefined) body.value = value;
      // Both values forwarded, and undefined deliberately omitted. This read
      // `=== false` while the schema had `.default(true)`, when omitting true
      // was right because true *was* the server default. With the schema now
      // optional, unset and true produced an identical body -- so
      // `scroll_to_find: true` never reached the server, and the retry quern
      // itself recommends ("retry with scroll_to_find=true") returned a
      // byte-identical response and looped.
      if (scroll_to_find !== undefined) body.scroll_to_find = scroll_to_find;
      if (include_screen_context) body.include_screen_context = true;
      if (capture_screenshots) body.capture_screenshots = true;
      if (settle_delay !== undefined) body.settle_delay = settle_delay;
      if (snapshot_depth !== undefined) body.snapshot_depth = snapshot_depth;
      if (deepen !== undefined) body.deepen = deepen;
      if (verify_navigation !== undefined) body.verify_navigation = verify_navigation;
      if (navigation_timeout !== undefined) body.navigation_timeout = navigation_timeout;
      if (note_unchanged !== undefined) body.note_unchanged = note_unchanged;
      if (verify_changed !== undefined) body.verify_changed = verify_changed;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/ui/tap-element",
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

  server.registerTool("swipe", {
    description: `Perform a swipe gesture from one point to another. With edge, a swipe from a screen edge that the system takes (back, home, Control Centre, notifications). With press, the finger is held at the start first: a press-then-drag, for drag-and-drop, reordering a row by its handle, or moving an icon or a pin. With hold, it rests at the end before lifting: a drag held at the screen edge turns the page under it, and a scroll stops where the finger does.`,
    inputSchema: strictParams({
      start_x: z.coerce.number().describe("Starting X coordinate"),
      start_y: z.coerce.number().describe("Starting Y coordinate"),
      end_x: z.coerce.number().describe("Ending X coordinate"),
      end_y: z.coerce.number().describe("Ending Y coordinate"),
      duration: z
        .coerce.number()
        .default(0.5)
        .describe("Swipe duration in seconds (default 0.5)"),
      press: z
        .coerce.number()
        .min(0)
        .max(10)
        .optional()
        .describe("Hold the finger down at the start this many seconds before moving: a press-then-drag, which drag-and-drop, reordering by a handle and moving an icon or a pin wait for (about 0.5-1 s). Omit for an ordinary swipe. Not on idb, which answers 400; not with edge on a simulator."),
      hold: z
        .coerce.number()
        .min(0)
        .max(10)
        .optional()
        .describe("Rest the finger still at the end this many seconds before lifting. With press, a drag held at the screen edge for about 1 s turns the home-screen page under it, so an icon can move to another page. An iPhone turned one page and dropped the icon there; a Pixel launcher keeps turning pages while held and returns an icon released at the edge, so hold briefly and drag again. Alone, a scroll that stops where the finger does instead of flinging on. Omit to lift at once. Not on idb, which answers 400."),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
      edge: z
        .enum(["left", "right", "top", "bottom"])
        .optional()
        .describe("Make it a swipe from this screen edge, which the system takes: back from the left, home from the bottom, Control Centre or the notification shade from the top. Start the swipe at that edge (within 3% of the screen) -- e.g. start_x 1 for the left; otherwise it is refused. On a simulator it needs sim-bridge, the default backend, which flags the touch as an edge swipe: idb, or WDA after start_driver, answers 400. An iPhone Duo answers 400 too: no edge gesture reached one. On a simulator turned with set_orientation, the edge is the turned screen's. Physical iPhones and Android need no flag."),
    }),
  }, async ({ start_x, start_y, end_x, end_y, duration, press, hold, udid, edge }) => {
    try {
      const body: Record<string, unknown> = {
        start_x,
        start_y,
        end_x,
        end_y,
        duration,
      };
      if (udid) body.udid = udid;
      if (edge) body.edge = edge;
      if (press) body.press = press;
      if (hold) body.hold = hold;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/ui/swipe",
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

  server.registerTool("gesture", {
    description: `Multi-finger gestures and timed taps on iOS and Android: pinch, rotate, two-finger pan, double tap, two-finger tap. For maps, photo viewers, zoomable canvases and anything that needs two fingers or a real double tap.

Centre it on x/y, or on the element a label or identifier names (one of the two). Then, by type:
- pinch: scale (above 1 spreads the fingers to zoom in, below 1 squeezes to zoom out); distance is the separation at the narrow end (default 60pt).
- rotate: degrees, positive clockwise; distance is the radius (default 80pt).
- pan: dx/dy in the screen's coordinates (points on iOS, pixels on Android), both fingers together.
- double_tap: count taps (default 2, 3 for a triple) inside the system's double-tap interval -- two separate tap calls can miss it.
- two_finger_tap: both fingers down and up together.

Returns where the fingers went. An app's recogniser reports a little less than was sent (a pinch from 40pt to 240pt reads as about 5x, not 6x), because it starts measuring only once the fingers pass its threshold. Works on iOS simulators, physical iPhones, and Android (needs scrcpy installed; otherwise a 400 says how). On Android coordinates are pixels and a pinch defaults to 30mm apart along the long axis, since many apps ignore fingers closer than ~27mm; a large scale may then not fit, and the 400 names the point.`,
    inputSchema: strictParams({
      type: z.enum(["pinch", "rotate", "pan", "double_tap", "two_finger_tap"]).describe("Which gesture"),
      x: z.coerce.number().finite().optional().describe("Centre X, in the screen's coordinates: points on iOS, pixels on Android"),
      y: z.coerce.number().finite().optional().describe("Centre Y, in the screen's coordinates: points on iOS, pixels on Android"),
      label: z.string().optional().describe("Centre on the element with this label"),
      identifier: z.string().optional().describe("Centre on the element with this accessibility identifier"),
      element_type: z.string().optional().describe("Narrow a label or identifier match by element type"),
      scale: z.coerce.number().finite().positive().optional().describe("pinch: end separation over start; >1 zooms in, <1 zooms out"),
      degrees: z.coerce.number().finite().min(-3600).max(3600).optional().describe("rotate: degrees to turn, positive clockwise (at most 3600 either way)"),
      dx: z.coerce.number().finite().optional().describe("pan: how far to move right, in the screen's coordinates (points on iOS, pixels on Android)"),
      dy: z.coerce.number().finite().optional().describe("pan: how far to move down, in the screen's coordinates (points on iOS, pixels on Android)"),
      distance: z.coerce.number().finite().positive().optional().describe("In the screen's coordinates. pinch: narrow-end separation (60pt; 30mm on Android). rotate: radius (80pt). pan, two_finger_tap: finger separation (40pt). Android scales the pt defaults by density"),
      angle: z.coerce.number().finite().optional().describe("pinch: the fingers' line, degrees from horizontal. rotate: where the fingers start"),
      duration: z.coerce.number().positive().max(10).optional().describe("pinch, rotate, pan: seconds from touch-down to lift (default 0.6)"),
      count: z.coerce.number().int().min(1).max(10).optional().describe("double_tap: taps (default 2). two_finger_tap: taps (default 1)"),
      interval: z.coerce.number().positive().max(1).optional().describe("Seconds between taps (default 0.08)"),
      udid: z.string().optional().describe("Target device UDID (defaults to active device)"),
    }),
  }, async (args) => {
    try {
      const body: Record<string, unknown> = {};
      for (const [k, v] of Object.entries(args)) if (v !== undefined) body[k] = v;
      const data = await apiRequest("POST", "/api/v1/device/ui/gesture", undefined, body);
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

  server.registerTool("wait_for_settle", {
    description: `Wait until the screen stops changing — the answer no sleep can give. Compares successive screenshots and returns once consecutive frames are effectively identical, so it adapts to whatever the screen is actually doing instead of guessing a duration. Use it after any action that starts a transition or an animation, and before interacting with a web view: web content is invisible to the accessibility tree, so nothing else can tell you it has finished drawing. It answers "has drawing stopped", NOT "has content arrived" -- a blank page still loading is perfectly still, and this will call it settled in under two seconds (measured against a stalled request: settled=true after 1.6s with a white screen). Raising the timeout does not help, because nothing is moving. For a slow load, wait for the content itself -- poll get_web_content until it returns elements, or wait_for_element for a native one -- and use this afterwards to let the result stop moving. Measured on a web form where typing is silently lost if it arrives early — a 0.2s sleep landed the keystroke 1 time in 5, a 1.0s sleep landed 5 of 5, and this landed 5 of 5 in about 0.67s. Returns settled=false with a reason when the timeout expires, which means something is animating rather than loading (a spinner, a video, a carousel) and will never settle — treat that as a signal about the screen, not a failure of the wait. Also reports last_change, the fraction of pixels that differed on the final comparison, which distinguishes "nearly settled" from "moving steadily".`,
    inputSchema: strictParams({
      timeout: z
        .coerce.number()
        .default(10)
        .describe("Seconds to wait before giving up (default 10)"),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ timeout, udid }) => {
    try {
      const body: Record<string, unknown> = { timeout };
      if (udid) body.udid = udid;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/ui/wait-settled",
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

  server.registerTool("get_web_content", {
    description: `Read web content inside a WKWebView on an iOS simulator, or on a physical iPhone on iOS 27+ read without WDA, where it adds what the tree lacks: DOM ids, tags, and which elements are interactive. On a simulator the tree walk stops at the web view, and quern adds the page's accessibility nodes to the tree by hit test (web_page: true; see get_ui_tree) -- in Safari, and in an app once a lookup has found one. This reads the live DOM through the simulator's Web Inspector and returns elements with real screen frames, including DOM ids and icon-only controls that carry only an aria-label. The results are merged into subsequent UI reads for about a minute, so tap_element, get_ui_tree and get_screen_summary all see them and you can tap by label as usual. That overlay is dropped as soon as anything changes the screen -- a tap, swipe, scroll or launch -- so call this again after each interaction with the page. A tap on a web element is verified against the live screen first, and returns not_found with reason "stale_web_content" rather than tapping the wrong thing if the page moved underneath it. Two routes, tried in that order. The Web Inspector gives real DOM ids and icon-only controls, and reaches an in-process WKWebView when the app sets webView.isInspectable = true (per instance, so one view opting in says nothing about another) and an SFSafariViewController with no opt-in at all, under bundle_id com.apple.SafariViewService. When the Inspector sees nothing, this falls back to hit-testing the screen, aimed by text recognition -- slower, and label-only with no DOM, but it is the only route into an ASWebAuthenticationSession, which is presented with no connected application at all. The response says which route answered, under "route", and when hit-testing answered, "inspector_reason" says why the Inspector did not. On a physical iPhone it goes through the phone's own Web Inspector, with no Xcode needed: turn on Settings > Apps > Safari > Advanced > Web Inspector first (the error says so when it is off); there is no hit-test fallback there. Android's accessibility tree already descends into WebView, and so does WDA's on a phone it reads — there, use get_ui_tree. Costs roughly a second on top of a UI tree read, so call it when a screen looks emptier than it should, then again after navigating or scrolling the page. If it reports anchored=false, the page was found but its position on screen could not be confirmed; the elements are withheld rather than returned at a guessed offset.`,
    inputSchema: strictParams({
      bundle_id: z
        .string()
        .optional()
        .describe(
          "Which connected app to read. Optional when only one connected app lists a web page, which is the usual case: background services the Inspector also lists have none and are not counted, and of several apps with pages the one whose page is on screen is read."
        ),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ bundle_id, udid }) => {
    try {
      const body: Record<string, unknown> = {};
      if (bundle_id) body.bundle_id = bundle_id;
      if (udid) body.udid = udid;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/ui/web-content",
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

  server.registerTool("get_web_console", {
    description: `Read a web page's recent console messages -- console.log/info/warn/error output, uncaught JavaScript errors and unhandled Promise rejections -- inside an app's WKWebView or Safari, on an iOS simulator or a physical iPhone (no Xcode needed; turn on Settings > Apps > Safari > Advanced > Web Inspector first). The device log capture does not carry a page's console, so this is where a web view's JS errors are. It reads what WebKit keeps for the page, including what was logged before you asked: about the last 100 messages, so on a page that logs a lot the oldest are gone (the answer says so with a note when it read 80 or more). Each message has level, text (every argument, not only the first), source ("console-api" for console calls, "javascript" for uncaught errors), timestamp (UTC), and url/line/column where the page gave one. levels filters, e.g. ["error"] for the errors alone; read says how many were there before the filter. The page is page_id with bundle_id, as get_web_content lists them, or the one page on screen. Nothing stays attached to the page after the read, so Safari's Develop menu can still inspect it. To see what an action logged, read once after it: older messages have earlier timestamps.`,
    inputSchema: strictParams({
      bundle_id: z
        .string()
        .optional()
        .describe("The app whose page to read, as get_web_content names it."),
      page_id: z
        .number()
        .int()
        .optional()
        .describe(
          "The page, from get_web_content's pages. Optional when one page is on screen."
        ),
      levels: z
        .array(z.enum(["log", "info", "debug", "warning", "error"]))
        .optional()
        .describe("Only messages at these levels, e.g. [\"error\"]."),
      timeout: z
        .number()
        .positive()
        .max(60)
        .optional()
        .describe("Seconds the page has to answer (default 10)."),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ bundle_id, page_id, levels, timeout, udid }) => {
    try {
      const body: Record<string, unknown> = {};
      if (bundle_id) body.bundle_id = bundle_id;
      if (page_id !== undefined) body.page_id = page_id;
      if (levels) body.levels = levels;
      if (timeout !== undefined) body.timeout = timeout;
      if (udid) body.udid = udid;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/ui/web-console",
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

  server.registerTool("evaluate_web_js", {
    description: `Run your own JavaScript in a web page inside an app or Safari, and get back what it gave -- on an iOS simulator, or on a physical iPhone with no Xcode needed (turn on Settings > Apps > Safari > Advanced > Web Inspector first; the error says so when it is off). For reading state the DOM does not show (a JS variable, localStorage, a framework's store), setting a value, calling a page function, or changing the DOM. It ACTS ON THE PAGE: what the script changes stays changed, and every call is logged as an action with its script. The page is page_id, as get_web_content lists it under "pages" (with bundle_id), or, without it, the one page on screen; with none or several on screen the error lists them. The answer has threw: true and the exception's text when the script threw (a thrown error is an answer, not a tool failure), and otherwise type and value: a primitive or a JSON-serialisable object by value; a DOM node by its description (value null); an object that cannot be serialised (a cycle) with a note. The value of a script is its last expression statement, as in a console, so "document.title" or "var n = 2; n * 21" both work. A returned Promise is awaited (awaited: true), and a rejection reads as a throw, so async work can be written as an async function called at the end: "(async () => (await fetch('/api/me')).status)()". timeout (default 10 s, at most 60) bounds the script and its Promise; a page that does not answer in time is an error, and whatever the script changed before then stays changed. The web content overlay from get_web_content is dropped afterwards, since the page may have changed: read it again before tapping web elements. Android's WebView is not reachable this way.`,
    inputSchema: strictParams({
      script: z
        .string()
        .min(1)
        .max(100000)
        .describe(
          "The JavaScript to run. Its value is the last expression statement's."
        ),
      bundle_id: z
        .string()
        .optional()
        .describe(
          "The app whose page to run in, as get_web_content names it. Needed only when page_id is listed by more than one app."
        ),
      page_id: z
        .number()
        .int()
        .optional()
        .describe(
          "The page, from get_web_content's pages. Optional when one page is on screen."
        ),
      timeout: z
        .number()
        .positive()
        .max(60)
        .optional()
        .describe("Seconds the script, and a Promise it returns, have to finish (default 10)."),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ script, bundle_id, page_id, timeout, udid }) => {
    try {
      const body: Record<string, unknown> = { script };
      if (bundle_id) body.bundle_id = bundle_id;
      if (page_id !== undefined) body.page_id = page_id;
      if (timeout !== undefined) body.timeout = timeout;
      if (udid) body.udid = udid;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/ui/web-js",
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

  server.registerTool("scroll_to_element", {
    description: `Scroll a scrollable container until an element is in view, WITHOUT tapping it. Resolve by identifier or label. In Safari on an iOS simulator, a page element near the toolbar or status bar is in view only once the page's viewport holds it, so this tries to scroll it clear of the bar that tap_element would refuse it under. When the page cannot be asked (no Web Inspector connection, a zoomed page), the element is judged by its frame alone, as elsewhere, and may still be under a bar; the next tap_element checks again on its own, refusing it as obstructed if the page answers then, or tapping with landing_unchecked if it cannot. When Safari's bars leave too little of the page to drag on, this gives up without dragging. Supported on Android and iOS (simulator + physical). Android drives a bounded swipe loop that re-checks the target by selector after each swipe, with no full UI-tree dump, so it avoids the dump-induced scroll a tree read can cause there. Android covers View RecyclerView, Compose LazyColumn, and Compose-in-ScrollView. On Android each direction of the sweep stops early at the list's end, and the sweep then turns round to search the other way; the whole search stops early only when a frame after each swipe confirms the screen does not scroll. A not_found carries \`scroll\` with \`swipes\` and \`moved\`; \`ends\` is there when a list end was found, and \`no_progress\` when the screen was confirmed not to scroll, and \`detail\` then says why it stopped, including when the bottom was never reached within max_swipes. An Android sweep also stops at a 120 s deadline: then \`scroll.timed_out\` is true with \`deadline_s\`, and \`detail\` says the search stopped before it had looked everywhere -- the element may be there, so that not_found is not a completed search. A miss that used its whole swipe budget without finding an end has neither, and \`detail\` says only that the element was not found after scrolling. On iOS, where reading the tree has no side effects, each swipe is followed by a full tree read that both looks for the target and shows whether the list moved. On a simulator each swipe is held at the end so the list stops where the finger does, and covers as much of the screen as the chrome leaves — about seven-tenths, with both ends kept off the navigation bar, an app's own header and the tab bar, because those handle a drag that starts on them. The idb fallback cannot hold a swipe, so it still flings and steps a quarter of the screen. On a physical device WDA's swipe returns only once the app is idle, so one read after each swipe is enough; on the other paths reads are repeated until two agree, so nothing is judged mid-bounce. A located-but-off-screen target is swiped toward by as much as it needs. A lazy list is swept blind: down until a swipe moves nothing, then up until one moves nothing again. Rows scrolled under the nav/status bar are rejected rather than counted as already visible. The first lookup also reads containers the static tree omits, so a target such as a tab-bar item is found without scrolling at all. On iOS it is bounded by a wall-clock deadline as well as the swipe budget (up to 2x max_swipes down, 3x in all). Returns the element's on-screen position once visible; 404 if it never appears. Abandoning the call stops the sweep. If your client times out and disconnects, the server stops driving the device rather than sweeping on for a caller that has gone — so the device is free for your next call instead of being swiped while you use it. You will not see a status for the abandoned call; you have already gone. The response carries "backend", which is how you tell which of those two simulator behaviours you actually got -- a sweep that overshoots looks the same whether it was sim-bridge behaving unexpectedly or a silent fall-back to idb's fling.`,
    inputSchema: strictParams({
      label: z
        .string()
        .optional()
        .describe("Exact visible text or content-description of the target"),
      identifier: z
        .string()
        .optional()
        .describe("Resource-id (package-stripped, e.g. \"button_log\")"),
      max_swipes: z
        .coerce.number()
        .int()
        .min(1)
        .max(50)
        .optional()
        .describe("Max scroll attempts before giving up. Default 10 on iOS and 30 on Android, whose swipes cover fewer rows (#232). On Android a direction can end sooner, at the list's end, the whole search stops sooner on a screen that does not scroll, and it stops at a 120 s deadline whatever this says -- then `scroll.timed_out` is true and the miss is not a completed search; the response's `scroll` says which."),
      snapshot_depth: z
        .coerce.number()
        .int()
        .min(1)
        .max(50)
        .optional()
        .describe("WDA snapshot depth for the sweep's reads (a physical iPhone, or a simulator after start_driver; on an iPhone on iOS 27+, passing it sends the sweep through WDA, so it needs WDA set up). Default 12, as for tap_element; a miss looks once more at the full depth (25), even when you pass a depth below it (see deepen); a not-found answer says how deep it looked."),
      deepen: z
        .boolean()
        .optional()
        .describe("Through WDA, a miss at snapshot_depth looks once more at the full depth -- bounded, and only after a quick shallow read -- so the depth you pass is a floor, not a ceiling (#494). Default true. Pass false for a read at exactly snapshot_depth: diagnostics, or checking that an element is NOT within a depth."),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ label, identifier, max_swipes, udid, snapshot_depth, deepen }) => {
    try {
      const body: Record<string, unknown> = {};
      if (max_swipes !== undefined) body.max_swipes = max_swipes;
      if (label) body.label = label;
      if (identifier) body.identifier = identifier;
      if (udid) body.udid = udid;
      if (snapshot_depth !== undefined) body.snapshot_depth = snapshot_depth;
      if (deepen !== undefined) body.deepen = deepen;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/ui/scroll-to-element",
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

  server.registerTool("type_text", {
    description: `Type text into an input field. PASS label OR identifier whenever you can: the field is then located, tapped, typed into and read back, so the call fails loudly if the text did not arrive. Without one the text goes wherever the keyboard happens to be pointed and nothing can check it -- on a screen with no text field at all this still returns ok, having typed into nothing, and a tap that failed to take focus looks identical to one that worked. The response reports verified: true|false so you can tell which you got, and with a field named, value: what the field now holds (never for a secure field). For an ordinary field the read-back is exact: if iOS rewrites the text -- auto-capitalization, auto-correction, smart punctuation -- the call fails and its error shows the field's value, rather than passing a field that holds something else. A secure field reports only dots, so it is checked by length alone. Verification costs a fresh UI read (~2s), which is why it is opt-in. On an iOS simulator read through sim-bridge, a field on a web page (Safari, or a WKWebView in an app) is found by label like a native one: a lookup that misses looks once more in the pages on screen, and a miss after a page search that ran out of time says so in its error, so look again. Through idb there is no page search. If it is still not found, get_web_content reads the page through the Web Inspector and may find it by its DOM label. On iOS simulators this attaches the simulated hardware keyboard before typing (required for shifted characters to retain their modifier), which hides the software keyboard — use set_hardware_keyboard with enabled=false afterward if a later step expects the software keyboard to be visible. On a physical iPhone on iOS 27+, driven over CoreDevice by default, keys go over a virtual hardware keyboard and the phone's own keyboard can change them (a Japanese one turned \"Hello abc\" into kana): with a field named, text the phone's keyboard or input method changed (kana or full-width characters from ASCII keys), or that has a character no US key types, is then set directly, and the response says set_through_accessibility: true -- the app's editing callbacks (input masks, formatters, shouldChangeCharactersIn) did not run for it. With no field named, text that has a character no US key types (accents, emoji, other scripts) is pasted: put on the phone's clipboard, pasted with Cmd+V, and the clipboard put back; the response's note says so, and the app sees one paste rather than a keystroke per character. Any other mismatch -- autocorrect, an input mask, a validator -- still fails as described above. input says which carried the keys.`,
    inputSchema: strictParams({
      label: z
        .string()
        .min(1)
        .optional()
        .describe("Field to type into, by visible text. Enables verification."),
      identifier: z
        .string()
        .min(1)
        .optional()
        .describe("Field to type into, by accessibility identifier. Enables verification."),
      text: z.string().describe("Text to type"),
      snapshot_depth: z
        .coerce.number()
        .int()
        .min(1)
        .max(50)
        .optional()
        .describe("WDA snapshot depth for the field lookup (a physical iPhone, or a simulator after start_driver; on an iPhone on iOS 27+, passing it sends the lookup and the keystrokes through WDA, so it needs WDA set up). Default: the full depth, 25. Pass less to read faster on a long list."),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
      include_screen_context: z
        .boolean()
        .default(false)
        .describe("Include a screen summary in the response after typing. Useful for detecting autocorrect issues. With landmarks loaded it also tries to identify the screen you landed on, so you do not need a follow-up get_screen_summary?identify=true: confidence is 'exact', 'ambiguous' (candidates lists them) or 'none', and identified_as is null when nothing matched. Nothing is added when no landmarks are loaded. The summary carries \"backend\", naming which of quern's UI backends read the screen ('sim-bridge' or 'idb' on a simulator, 'wda' on a physical iPhone or a simulator after start_driver, 'coredevice' on a physical iPhone whose server reads whole screens without WDA, 'u2' on Android) -- worth checking if the screen you landed on is not the one you expected. A summary that could not be read within 25 s, or at all, comes back as an error field saying why; the action itself was still done."),
      capture_screenshots: z
        .boolean()
        .default(false)
        .describe("Capture before/after screenshots around the text entry."),
      settle_delay: z
        .coerce.number()
        .min(0)
        .max(10)
        .optional()
        .describe("Seconds to wait before capturing after screenshot/screen context (default 1.0)."),
    }),
  }, async ({ text, label, identifier, udid, snapshot_depth, include_screen_context, capture_screenshots, settle_delay }) => {
    try {
      const body: Record<string, unknown> = { text };
      if (label) body.label = label;
      if (identifier) body.identifier = identifier;
      if (udid) body.udid = udid;
      if (snapshot_depth !== undefined) body.snapshot_depth = snapshot_depth;
      if (include_screen_context) body.include_screen_context = true;
      if (capture_screenshots) body.capture_screenshots = true;
      if (settle_delay !== undefined) body.settle_delay = settle_delay;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/ui/type",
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

  server.registerTool("clear_text", {
    description: `Clear a text field (select-all + delete), before type_text when the field already holds content. Pass label or identifier to say WHICH field: without one this picks the first field that has a value, which is not the field you just tapped -- on a sign-in form, clearing before typing the password finds the email field and empties that instead. Focus cannot be detected; the accessibility tree does not report it. A web field is cleared through the Web Inspector when the page is visible to it (a few milliseconds), and by keystroke otherwise -- about 63ms per character, so a long value takes seconds. Either way the field ends empty. Secure text fields (passwords) may not support select-all at all.`,
    inputSchema: strictParams({
      label: z
        .string()
        .optional()
        .describe("Exact visible text or content-description of the field to clear"),
      identifier: z
        .string()
        .optional()
        .describe("Accessibility identifier of the field to clear"),
      snapshot_depth: z
        .coerce.number()
        .int()
        .min(1)
        .max(50)
        .optional()
        .describe("WDA snapshot depth for the field lookup (a physical iPhone, or a simulator after start_driver; on an iPhone on iOS 27+, passing it sends the lookup and the keystrokes through WDA, so it needs WDA set up). Default: the full depth, 25. Pass less to read faster on a long list."),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ label, identifier, udid, snapshot_depth }) => {
    try {
      const body: Record<string, unknown> = {};
      if (label) body.label = label;
      if (identifier) body.identifier = identifier;
      if (udid) body.udid = udid;
      if (snapshot_depth !== undefined) body.snapshot_depth = snapshot_depth;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/ui/clear",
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

  server.registerTool("press_button", {
    description: `Press a hardware button on the device. iOS: HOME, LOCK, SIDE_BUTTON, SIRI, APPLE_PAY; a physical iPhone also takes volumeUp and volumeDown. By default on iOS 27+, home and the volume buttons on a physical iPhone go over CoreDevice HID rather than WDA. Android: home, back, recents, volumeUp, volumeDown, power, enter, delete, menu. On a simulator, HOME waits up to 2 s for the home screen to be in front of screen reads, which show the app that left until it is: front_confirmed is true when it got there, false (with a warning) when reads still showed the app, null when quern could not tell. Act on the screen only once it is true, or after wait_for_element.`,
    inputSchema: strictParams({
      button: z
        .string()
        .describe(
          "Button name. iOS: HOME, LOCK, SIDE_BUTTON, SIRI, APPLE_PAY; a physical iPhone also takes volumeUp, volumeDown. Android: home, back, recents, volumeUp, volumeDown, power, enter, delete, menu"
        ),
      udid: z
        .string()
        .optional()
        .describe("Target device UDID (defaults to active device)"),
    }),
  }, async ({ button, udid }) => {
    try {
      const body: Record<string, unknown> = { button };
      if (udid) body.udid = udid;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/ui/press",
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
}
