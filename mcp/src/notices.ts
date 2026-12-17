/** Getting held-session notices to the agent (#254).
 *
 * An agent cannot receive a push, so what it needs to know about its held
 * session -- "quern restarted, your reservations are gone" -- rides on its next
 * tool result. At the tool layer, not on API answers: several tools read only
 * part of the server's JSON (a build's summary, a progress poll), and a notice
 * attached to a field they drop was lost (review). Here it is appended to the
 * result itself, as its own text item, whatever the tool did.
 */
import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { discoverServer } from "./config.js";
import { sessionNotices } from "./http.js";
import { withRemotePaths } from "./remote-paths.js";
import type { SkewWatch } from "./version-skew.js";

type ToolResult = { content?: { type: string; text?: string }[]; [k: string]: unknown };

/** `result` with any pending notices appended, each delivered once. */
export function withSessionNotices<T>(result: T): T {
  if (!sessionNotices.length || !result || typeof result !== "object") return result;
  const r = result as unknown as ToolResult;
  if (!Array.isArray(r.content)) return result;
  const notes = sessionNotices.splice(0).map((n) => ({ type: "text", text: `quern session notice: ${n}` }));
  return { ...r, content: [...r.content, ...notes] } as unknown as T;
}

/** `result` with `text` appended as a quern notice: one that stands, carried
 * on every result for as long as it holds rather than delivered once. */
export function withStandingNotice<T>(result: T, text: string | undefined): T {
  if (!text || !result || typeof result !== "object") return result;
  const r = result as unknown as ToolResult;
  if (!Array.isArray(r.content)) return result;
  return { ...r, content: [...r.content, { type: "text", text: `quern notice: ${text}` }] } as unknown as T;
}

/** Make every tool registered on `server` from now on deliver notices -- and,
 * when the server is another machine, say whose paths its answers carry and
 * attach the screenshots it saved (remote-paths.ts, #254 phase 3b). With
 * `skew`, each call also starts a version check when one is due, and every
 * result carries a version mismatch for as long as there is one (#564). */
export function deliverSessionNotices(server: McpServer, skew?: SkewWatch): void {
  const register = server.registerTool.bind(server) as (...a: unknown[]) => unknown;
  (server as unknown as { registerTool: (...a: unknown[]) => unknown }).registerTool = (
    name: unknown, config: unknown, handler: unknown,
  ) => register(name, config, async (...args: unknown[]) => {
    skew?.refreshIfDue();
    const result = withSessionNotices(await withRemotePaths(String(name),
      await (handler as (...a: unknown[]) => Promise<unknown>)(...args), discoverServer));
    return withStandingNotice(result, skew?.notice());
  });
}
