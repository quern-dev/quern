import { request as httpRequest } from "node:http";
import { request as httpsRequest } from "node:https";

import { randomBytes } from "node:crypto";
import { Agent, fetch as undiciFetch } from "undici";
import { discoverServer } from "./config.js";
import { PinMismatch, pinnedAgent } from "./remote.js";

/** A dispatcher that connects directly: what this Mac's server is reached
 * through, so NODE_USE_ENV_PROXY / --use-env-proxy and HTTP_PROXY never route
 * a request -- and the key in it -- through a proxy. */
const DIRECT = new Agent();

/** fetch, pinned to a remote quern's certificate when the server is one
 * (#254, phase 3); Node's own fetch otherwise. `noTimeouts` drops undici's
 * header and body timeouts, for requests that wait on a build. */
export async function serverFetch(
  server: { fingerprint?: string },
  url: string,
  init: RequestInit = {},
  { noTimeouts = false } = {},
): Promise<Response> {
  if (!server.fingerprint) {
    // Never through a proxy from the environment, which would be handed the
    // key: an explicit dispatcher is used whatever NODE_USE_ENV_PROXY says
    // (#607 review).
    return (await undiciFetch(url, { ...(init as object), dispatcher: DIRECT })) as unknown as Response;
  }
  try {
    return (await undiciFetch(url, {
      ...(init as object),
      dispatcher: pinnedAgent(server.fingerprint, { timeouts: !noTimeouts }),
    })) as unknown as Response;
  } catch (e) {
    // undici reports a refused connector as "fetch failed", the reason on
    // `cause`: a pin mismatch must reach the agent in its own words.
    const cause = (e as { cause?: unknown })?.cause;
    if (cause instanceof PinMismatch) throw cause;
    throw e;
  }
}

/** The server's rule for a session id (server/session.py).
 *
 * Declared before SESSION_ID, which reads it while the module loads. Below it,
 * it is in its temporal dead zone at that moment: with QUERN_SESSION set, the
 * MCP server threw on startup and never served a tool. Without it the pattern
 * is never read, so only a run with the variable set could see it -- found by
 * the live two-agent test, not the unit tests. */
export const SESSION_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:@-]{0,63}$/;

/** Which agent session this MCP process serves, sent as X-Quern-Session on
 * every request so the server can say who asked for each action (#254).
 *
 * Measured to be one MCP process per agent session: four Claude Code sessions
 * on one machine ran four of these, each the child of its own session. So
 * even the random fallback lives exactly as long as the session, with no
 * cooperation needed from the agent. (A random id does not survive an MCP
 * restart -- a reconnect mints a new one, and earlier actions stop being
 * "mine". The Claude id does.)
 *
 * Under Claude Code it is the agent's own session id, which names its
 * transcript, so a reader can open the conversation behind an action -- and
 * the same id reaches the agent's Bash commands, so the CLI attributes them
 * the same way. Another MCP client gets a random id. QUERN_SESSION overrides
 * both, for a caller that wants a name it chose. Attribution, not authority. */
export const SESSION_ID: string = mintSessionId(
  process.env.QUERN_SESSION, process.env.CLAUDE_CODE_SESSION_ID);

/** Headers for any request to the quern API: the key, and who is asking.
 *
 * The one place they are built. Two screenshot tools used to call fetch with
 * only the Authorization header, so two of the commonest actions an agent
 * takes were the two the server could not attribute (#254 review). A test
 * fails if an Authorization header is written anywhere else in mcp/src. */
/** Things the agent should know about its held session (held-session.ts),
 * delivered on its next tool result (notices.ts): an agent cannot receive a
 * push, so this is the only way a lost reservation reaches it. */
export const sessionNotices: string[] = [];

export function quernHeaders(apiKey: string): Record<string, string> {
  return { Authorization: `Bearer ${apiKey}`, "X-Quern-Session": SESSION_ID };
}

/** The rule every quern client shares (server/session.py session_from_env):
 * QUERN_SESSION if valid; else `claude-<id>` under Claude Code, whose session
 * id names the agent's transcript in ~/.claude/projects and is also in the
 * environment of the agent's Bash commands, so CLI calls the agent makes land
 * under the same session; else a random id for this process. */
export function mintSessionId(
  override: string | undefined, claudeSession?: string | undefined,
): string {
  const named = override?.trim();
  if (named && SESSION_ID_PATTERN.test(named)) return named;
  const claude = `claude-${claudeSession?.trim() ?? ""}`;
  if (claudeSession?.trim() && SESSION_ID_PATTERN.test(claude)) return claude;
  return `mcp-${randomBytes(4).toString("hex")}`;
}

/** One request with no client-side timeout at all.
 *
 * `fetch` cannot make one. Its HTTP client gives up on a response whose
 * headers have not arrived in 300s, whatever signal it is passed, and a
 * Gradle or Xcode build answers only when it is done -- so a build that took
 * six minutes and succeeded read as a failed tool call. The server bounds
 * its own builds; the client waiting for them must not add a second, shorter
 * limit of its own.
 */
export function requestWithoutTimeout(
  url: URL,
  method: string,
  headers: Record<string, string>,
  body?: string,
  /** Aborts the request: the connection is closed, so the server sees its
   * caller leave and stops what it was doing for it (#813). */
  signal?: AbortSignal,
): Promise<{ status: number; text: string }> {
  const send = url.protocol === "https:" ? httpsRequest : httpRequest;
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(signal.reason ?? new Error("aborted"));
      return;
    }
    // agent: false -- not the global agent, which NODE_USE_ENV_PROXY routes
    // through HTTP_PROXY, key and all (measured on Node 22.23; #607 review).
    // `signal` closes the socket on abort, and the request then errors.
    const req = send(url, { method, headers, agent: false, signal }, (res) => {
      const chunks: Buffer[] = [];
      res.on("data", (c: Buffer) => chunks.push(c));
      res.on("end", () =>
        resolve({ status: res.statusCode ?? 0, text: Buffer.concat(chunks).toString("utf8") })
      );
      res.on("error", reject);
    });
    req.on("error", reject);
    if (body !== undefined) req.write(body);
    req.end();
  });
}

/** The server answered, with a status outside 2xx. The message keeps the form
 * `HTTP <status>: <body>` -- callers match on it, and a structured refusal (a
 * 409 naming what covers an element, a 423 naming who holds a device) has to
 * reach the agent whole. */
export class ServerRefused extends Error {
  constructor(readonly status: number, readonly body: string) {
    super(`HTTP ${status}: ${body}`);
    this.name = "ServerRefused";
  }
}

/** No connection was made, so nothing answered: the one failure where "is the
 * server running?" is the right question (#471). */
export class ServerUnreachable extends Error {
  constructor(readonly url: string, readonly code: string, options?: { cause?: unknown }) {
    super(`Could not connect to Quern at ${url} (${code})`, options);
    this.name = "ServerUnreachable";
  }
}

/** Connected (or may have), but no answer arrived in time. Not "unreachable":
 * a long tree read or a build can keep a healthy server busy. */
export class ServerTimeout extends Error {
  constructor(readonly url: string, readonly ms: number, options?: { cause?: unknown }) {
    const wait = ms < 1000 ? `${ms}ms` : `${Math.round(ms / 1000)}s`;
    super(`Quern at ${url} did not answer within ${wait}`, options);
    this.name = "ServerTimeout";
  }
}

/** Error codes that mean the connection was never made, so a request cannot
 * have reached the server. Node's fetch reports these as `fetch failed` with
 * the code on `cause` (measured on Node 22: ECONNREFUSED for a closed port).
 * Anything else -- a reset, a timeout -- may have arrived first. */
export const NEVER_CONNECTED = new Set([
  "ECONNREFUSED", "ENOTFOUND", "EAI_AGAIN", "EHOSTUNREACH", "ENETUNREACH", "EADDRNOTAVAIL",
  // fetch's own connect timeout (undici), and the OS connect timeout node's
  // http client reports on the no-timeout path: a blackholed host, never
  // connected (#471 review, both reproduced).
  "UND_ERR_CONNECT_TIMEOUT", "ETIMEDOUT",
]);

export function connectionCode(e: unknown): string | undefined {
  const pick = (x: unknown) =>
    x && typeof x === "object" && typeof (x as { code?: unknown }).code === "string"
      ? (x as { code: string }).code
      : undefined;
  return pick((e as { cause?: unknown })?.cause) ?? pick(e);
}

/** Whether an error means nothing answered: typed by apiRequest, or a raw fetch
 * failure from a caller that fetches for itself. */
export function isUnreachable(e: unknown): boolean {
  return e instanceof ServerUnreachable || NEVER_CONNECTED.has(connectionCode(e) ?? "");
}

export async function apiRequest(
  method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE",
  path: string,
  params?: Record<string, string | number | boolean | string[] | undefined>,
  body?: unknown,
  /** Milliseconds, or "none" for a request that may legitimately take longer
   * than fetch's built-in 300s wait for headers: a build. */
  timeoutMs?: number | "none",
  /** Another server than the one this MCP uses now: the one a switch left. */
  target?: ReturnType<typeof discoverServer>,
  /** The tool call's own signal: a cancelled call closes its request, so the
   * server stops work it was doing for a caller that has gone. */
  signal?: AbortSignal,
): Promise<unknown> {
  const text = await apiRequestText(method, path, params, body, timeoutMs, target, signal);
  if (!text) return null;
  return JSON.parse(text);
}

/** apiRequest for a route that answers text rather than JSON (the text UI
 * tree, #636): the body as it came, with every failure typed the same way. */
export async function apiRequestText(
  method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE",
  path: string,
  params?: Record<string, string | number | boolean | string[] | undefined>,
  body?: unknown,
  timeoutMs?: number | "none",
  target?: ReturnType<typeof discoverServer>,
  signal?: AbortSignal,
): Promise<string> {
  const server = target ?? discoverServer();
  const url = new URL(path, server.url);

  if (params) {
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== null) {
        if (Array.isArray(v)) {
          for (const item of v) url.searchParams.append(k, String(item));
        } else {
          url.searchParams.set(k, String(v));
        }
      }
    }
  }

  const headers: Record<string, string> = quernHeaders(server.apiKey);

  const init: RequestInit = { method, headers };

  const signals: AbortSignal[] = [];
  if (typeof timeoutMs === "number" && timeoutMs) signals.push(AbortSignal.timeout(timeoutMs));
  if (signal) signals.push(signal);
  if (signals.length) init.signal = signals.length === 1 ? signals[0] : AbortSignal.any(signals);

  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }

  let status: number;
  let text: string;
  try {
    if (server.fingerprint) {
      // A remote quern: undici, pinned -- with its own timeouts dropped for
      // a request that must wait as long as the server takes.
      const resp = await serverFetch(server, url.toString(), init,
                                     { noTimeouts: timeoutMs === "none" });
      status = resp.status;
      text = await resp.text();
    } else if (timeoutMs === "none") {
      ({ status, text } = await requestWithoutTimeout(
        url, method, headers, init.body as string | undefined, signal));
    } else {
      // Direct, never through a proxy from the environment, which would be
      // handed the key (CodeRabbit). Node's own fetch happens to go direct
      // too, but only because importing undici replaces the env-proxy
      // dispatcher Node installs (measured, Node 22.23): not to be relied on.
      const resp = await serverFetch(server, url.toString(), init);
      status = resp.status;
      text = await resp.text();
    }
  } catch (e) {
    if (e instanceof PinMismatch) throw e;
    const code = connectionCode(e);
    if (code && NEVER_CONNECTED.has(code)) {
      throw new ServerUnreachable(server.url, code, { cause: e });
    }
    const name = (e as { name?: unknown })?.name;
    // Only the timeout signal's own error: nothing else aborts this request,
    // and a manual abort reported as a timeout would carry a false wait and a
    // retry hint (CodeRabbit, #472).
    if (name === "TimeoutError" && typeof timeoutMs === "number" && !signal?.aborted) {
      throw new ServerTimeout(server.url, timeoutMs, { cause: e });
    }
    throw e; // a reset or similar: may have been delivered, so reported as it is
  }
  if (status < 200 || status > 299) {
    throw new ServerRefused(status, text);
  }
  return text;
}

/** Whether the server answered. Any answer counts: the question is whether
 * anything is listening, and a later request reports its own status. */
export async function probeServer(): Promise<boolean> {
  const server = discoverServer();
  try {
    await serverFetch(server, new URL("/health", server.url).toString(), {
      signal: AbortSignal.timeout(3000),
    });
    console.error(`Connected to Quern at ${server.url}`);
    return true;
  } catch {
    if (server.source === "default") {
      // Naming the guessed URL here read as "your server at 9100 is down",
      // which sent people to look at a port the server may never have used.
      console.error(
        "WARNING: No running Quern found (~/.quern/state.json is missing) — " +
          "use the ensure_server tool to start it"
      );
    } else {
      console.error(
        `WARNING: Cannot reach Quern at ${server.url} — use ensure_server tool to start it`
      );
    }
    return false;
  }
}
