/** Telling the agent when this MCP and the quern server are different versions (#564).
 *
 * `quern update` restarts the server and not this process: a client that has
 * not reconnected keeps running the old wrapper, with the old tools, their old
 * descriptions and the old handlers, and nothing said so. The startup check
 * (checkVersionSkew in index.ts) ran once, before any update, and wrote to
 * stderr, which neither the user nor the agent reads. So the version is asked
 * again while this process runs, and a mismatch rides on every tool result
 * until it is gone.
 *
 * Never in a tool call's way: a check is started alongside a call when one is
 * due, never awaited by it, and its answer is read from what the last check
 * found. A server that cannot be asked leaves no notice. A remote quern is not
 * checked: a different version there is that machine's, and reconnecting this
 * MCP does nothing about it.
 */

/** How long a check's answer stands when nothing says the server restarted. */
export const RECHECK_MS = 3 * 60_000;
/** How long the health request may take. */
export const HEALTH_TIMEOUT_MS = 2000;

export interface SkewTarget {
  url: string;
  source: string;
  fingerprint?: string;
}

export interface SkewDeps {
  /** This process's version, read once when it started. */
  running: string;
  /** The wrapper's version on disk now, which `quern update` changes. */
  onDisk: () => string;
  /** The server requests go to now. May throw when nothing says where. */
  target: () => SkewTarget;
  /** The server's version, or undefined when it could not be asked. */
  serverVersion: (target: SkewTarget) => Promise<string | undefined>;
  /** Something that changes when this Mac's server restarts (state.json's
   * pid and start time), or undefined when there is nothing to read. */
  serverInstance: () => string | undefined;
  now?: () => number;
  recheckMs?: number;
}

export interface SkewWatch {
  /** Start a check if one is due. Returns at once. */
  refreshIfDue(): void;
  /** Make the next refreshIfDue check whatever the time: the server restarted. */
  markStale(): void;
  /** What the last check found to tell the agent, if anything. */
  notice(): string | undefined;
  /** The check in progress, for tests and for startup. */
  settled(): Promise<void>;
}

function unusable(v: string | undefined): boolean {
  return !v || v === "unknown";
}

/** The notice for a server at `server` and this process at `running`, with the
 * wrapper on disk at `onDisk`; undefined when they agree or one is unknown. */
export function skewNotice(running: string, onDisk: string, server: string | undefined): string | undefined {
  if (unusable(running) || unusable(server) || server === running) return undefined;
  if (onDisk === server) {
    return `quern was updated to ${server}; this MCP is still ${running}, so its tools, their ` +
      `descriptions and their handling are ${running}'s, and any tools ${server} added are missing. ` +
      "Ask the user to reconnect the quern-debug MCP server (in Claude Code: run /mcp and " +
      "reconnect quern-debug) to get the new tools.";
  }
  return `this MCP is ${running} but the quern server is ${server}: one was updated and the ` +
    "other was not, so tools may be missing or behave differently. Ask the user to run " +
    "`quern update` to bring both to the same version, then reconnect the quern-debug MCP " +
    "server (in Claude Code: /mcp).";
}

export function createSkewWatch(deps: SkewDeps): SkewWatch {
  const now = deps.now ?? Date.now;
  const recheckMs = deps.recheckMs ?? RECHECK_MS;
  let current: string | undefined;
  let checkedAt = Number.NEGATIVE_INFINITY;
  let instance: string | undefined;
  let stale = false;
  let inFlight: Promise<void> | null = null;

  const readInstance = (): string | undefined => {
    try {
      return deps.serverInstance();
    } catch {
      return undefined;
    }
  };

  async function check(): Promise<void> {
    let target: SkewTarget;
    try {
      target = deps.target();
    } catch {
      current = undefined;
      return;
    }
    if (target.source === "remote") {
      current = undefined;
      return;
    }
    let version: string | undefined;
    try {
      version = await deps.serverVersion(target);
    } catch {
      version = undefined;
    }
    let onDisk = "unknown";
    try {
      onDisk = deps.onDisk();
    } catch {
      // unreadable: read as neither side's
    }
    current = version === undefined ? undefined : skewNotice(deps.running, onDisk, version);
  }

  return {
    refreshIfDue() {
      if (inFlight) return;
      const seen = readInstance();
      const restarted = seen !== undefined && seen !== instance;
      if (!stale && !restarted && now() - checkedAt < recheckMs) return;
      stale = false;
      instance = seen;
      checkedAt = now();
      inFlight = check().finally(() => {
        inFlight = null;
      });
    },
    markStale() {
      stale = true;
    },
    notice() {
      return current;
    },
    settled() {
      return inFlight ?? Promise.resolve();
    },
  };
}
