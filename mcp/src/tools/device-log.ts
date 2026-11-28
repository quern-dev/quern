import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { apiRequest } from "../http.js";
import { strictParams, errorText } from "./helpers.js";

export function registerDeviceLogTools(server: McpServer): void {
  server.registerTool("start_device_logging", {
    description: `Start capturing logs from a physical iOS device or Android device/emulator.

iOS: Uses pymobiledevice3 syslog. Captures os_log/Logger output with source="device".
Android: Uses adb logcat. Captures logcat output with source="logcat".

Use process or match filters to limit noise. Use the preset parameter to
apply an ingestion filter at start time (e.g. "device-quiet" to exclude
system daemons), and subsystems / exclude_subsystems to narrow it by subsystem
from the first line: one chatty subsystem can otherwise fill the buffer and
evict the lines you came for within seconds. A truncated log answer's
eviction_note names what is doing that.

NOTE (iOS): Does NOT capture print() — use os.Logger instead.`,
    inputSchema: strictParams({
      udid: z
        .string()
        .optional()
        .describe("Device UDID (defaults to active device)"),
      process: z
        .string()
        .optional()
        .describe("Filter by process name (e.g. 'MyApp')"),
      match: z
        .string()
        .optional()
        .describe("Filter by message content substring"),
      preset: z
        .string()
        .optional()
        .describe("Apply an ingestion filter preset at start (e.g. 'device-quiet', which drops noisy system daemons, CoreBrightness, and every com.apple.* entry below error -- Apple's errors and faults are kept. The com.apple.* rule needs a pymobiledevice3 with syslog --format json: the response's 'format' says which is in use, with a warning when it is 'text')"),
      subsystems: z
        .array(z.string())
        .optional()
        .describe("Keep only entries from these subsystems -- each matched against the os_log subsystem and the sending library (e.g. com.apple.BackBoard). Applied as set_log_filter's: replaces a preset's list"),
      exclude_subsystems: z
        .array(z.string())
        .optional()
        .describe("Drop entries from these subsystems -- each matched against the os_log subsystem and the sending library (e.g. CoreBrightness). Replaces a preset's list, as set_log_filter does"),
    }),
  }, async ({ udid, process, match, preset, subsystems, exclude_subsystems }) => {
    try {
      const body: Record<string, unknown> = {};
      if (udid) body.udid = udid;
      if (process) body.process = process;
      if (match) body.match = match;
      if (preset) body.preset = preset;
      if (subsystems !== undefined) body.subsystems = subsystems;
      if (exclude_subsystems !== undefined) body.exclude_subsystems = exclude_subsystems;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/logging/device/start",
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

  server.registerTool("stop_device_logging", {
    description: `Stop capturing logs from a physical iOS or Android device.`,
    inputSchema: strictParams({
      udid: z
        .string()
        .optional()
        .describe("Device UDID (defaults to active device)"),
    }),
  }, async ({ udid }) => {
    try {
      const body: Record<string, unknown> = {};
      if (udid) body.udid = udid;

      const data = await apiRequest(
        "POST",
        "/api/v1/device/logging/device/stop",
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
