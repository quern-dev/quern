// Runs against the compiled output: `npm run build && npm test`.
// #564: after `quern update`, an MCP that was not reconnected kept running the
// old wrapper, and nothing told the agent.
import assert from "node:assert/strict";
import { test } from "node:test";

import { createSkewWatch, skewNotice, RECHECK_MS } from "../dist/version-skew.js";
import { withStandingNotice } from "../dist/notices.js";

function rig({ running = "0.28.0", onDisk = "0.28.0", server = "0.28.0", source = "state" } = {}) {
  const r = {
    running, onDisk, server, source, instance: "9110 1:a", clock: 0, asked: 0,
    gate: null,
  };
  r.watch = createSkewWatch({
    running: r.running,
    onDisk: () => r.onDisk,
    target: () => ({ url: "http://127.0.0.1:9110", source: r.source }),
    serverVersion: async () => {
      r.asked += 1;
      if (r.gate) await r.gate;
      if (r.server instanceof Error) throw r.server;
      return r.server;
    },
    serverInstance: () => r.instance,
    now: () => r.clock,
  });
  r.check = async () => {
    r.watch.refreshIfDue();
    await r.watch.settled();
    return r.watch.notice();
  };
  return r;
}

test("the same version on both sides says nothing", async () => {
  assert.equal(await rig().check(), undefined);
});

test("an update this process missed says to reconnect, naming both versions", async () => {
  const r = rig();
  assert.equal(await r.check(), undefined);
  // quern update: new wrapper on disk, server restarted on the new version.
  r.onDisk = "0.29.0";
  r.server = "0.29.0";
  r.instance = "9110 2:b";
  const notice = await r.check();
  assert.match(notice, /installed files are now 0\.29\.0, but this MCP process is still 0\.28\.0/);
  assert.match(notice, /reconnect/);
  assert.match(notice, /\/mcp/);
  assert.doesNotMatch(notice, /quern update/);
});

test("a server behind this MCP says to run quern update", async () => {
  // An update that failed half-way: the wrapper is new, the server is not.
  const notice = await rig({ running: "0.29.0", onDisk: "0.29.0", server: "0.28.0" }).check();
  assert.match(notice, /this MCP is 0\.29\.0 but the quern server is 0\.28\.0/);
  assert.match(notice, /`quern update`/);
});

test("a server restart is noticed at the next call, not after the interval", async () => {
  const r = rig();
  await r.check();
  assert.equal(r.asked, 1);
  r.clock += 1000;
  await r.check();
  assert.equal(r.asked, 1, "nothing due: no request");
  r.server = "0.29.0";
  r.onDisk = "0.29.0";
  r.instance = "9110 2:b";
  assert.match(await r.check(), /are now 0\.29\.0/);
  assert.equal(r.asked, 2);
});

test("without a restart it is asked again only after the interval", async () => {
  const r = rig();
  await r.check();
  r.server = "0.29.0";
  r.onDisk = "0.29.0";
  r.clock += RECHECK_MS - 1;
  assert.equal(await r.check(), undefined);
  assert.equal(r.asked, 1);
  r.clock += 1;
  assert.match(await r.check(), /are now 0\.29\.0/);
});

test("markStale makes the next call check: the held session reconnected", async () => {
  const r = rig();
  await r.check();
  r.server = "0.29.0";
  r.onDisk = "0.29.0";
  r.watch.markStale();
  assert.match(await r.check(), /are now 0\.29\.0/);
});

test("the notice goes when the versions agree again", async () => {
  const r = rig({ running: "0.29.0", onDisk: "0.29.0", server: "0.28.0" });
  assert.ok(await r.check());
  r.server = "0.29.0";
  r.instance = "9110 2:b";
  assert.equal(await r.check(), undefined);
});

test("a server that cannot be asked says nothing", async () => {
  for (const server of [undefined, new Error("ECONNREFUSED")]) {
    const r = rig({ running: "0.27.0" });
    r.server = server;
    assert.equal(await r.check(), undefined);
    assert.equal(r.asked, 1);
  }
});

test("an unknown version on either side says nothing", async () => {
  assert.equal(await rig({ running: "unknown", server: "0.29.0" }).check(), undefined);
  assert.equal(await rig({ server: "unknown" }).check(), undefined);
});

test("a remote quern is not checked", async () => {
  const r = rig({ source: "remote", server: "0.20.0" });
  assert.equal(await r.check(), undefined);
  assert.equal(r.asked, 0);
});

test("a check never holds up the call that started it", async () => {
  const r = rig({ server: "0.29.0", onDisk: "0.29.0" });
  let open;
  r.gate = new Promise((resolve) => { open = resolve; });
  r.watch.refreshIfDue();
  // The call reads what is known now, while the request hangs.
  assert.equal(r.watch.notice(), undefined);
  r.watch.refreshIfDue();
  assert.equal(r.asked, 1, "one request in flight at a time");
  open();
  await r.watch.settled();
  assert.match(r.watch.notice(), /are now 0\.29\.0/);
});

test("a target that cannot be found says nothing", async () => {
  const watch = createSkewWatch({
    running: "0.28.0", onDisk: () => "0.29.0",
    target: () => { throw new Error("no state.json"); },
    serverVersion: async () => "0.29.0", serverInstance: () => undefined,
  });
  watch.refreshIfDue();
  await watch.settled();
  assert.equal(watch.notice(), undefined);
});

test("skewNotice is a pure function of the three versions", () => {
  assert.equal(skewNotice("1.0.0", "1.0.0", "1.0.0"), undefined);
  assert.match(skewNotice("1.0.0", "1.1.0", "1.1.0"), /reconnect/);
  assert.match(skewNotice("1.0.0", "1.2.0", "1.1.0"), /quern update/);
});

test("a standing notice rides on every result, after the tool's own output", () => {
  const result = { content: [{ type: "text", text: "ok" }] };
  const once = withStandingNotice(result, "versions differ");
  assert.deepEqual(once.content.map((c) => c.text), ["ok", "quern notice: versions differ"]);
  const again = withStandingNotice(result, "versions differ");
  assert.equal(again.content.length, 2, "not used up by the first delivery");
  assert.equal(withStandingNotice(result, undefined), result);
});

test("every registered tool starts a due check and carries the mismatch", async () => {
  const { deliverSessionNotices } = await import("../dist/notices.js");
  const registered = {};
  const server = { registerTool: (name, config, handler) => { registered[name] = handler; } };
  const r = rig();
  deliverSessionNotices(server, r.watch);
  server.registerTool("tap", {}, async () => ({ content: [{ type: "text", text: "tapped" }] }));

  let out = await registered.tap({});
  assert.deepEqual(out.content.map((c) => c.text), ["tapped"]);
  assert.equal(r.asked, 1, "the call started the first check");

  r.server = "0.29.0";
  r.onDisk = "0.29.0";
  r.instance = "9110 2:b";
  await registered.tap({});          // sees the restart, starts the check
  await r.watch.settled();
  out = await registered.tap({});
  assert.equal(out.content[0].text, "tapped");
  assert.match(out.content[1].text, /^quern notice: the quern server and this MCP's installed files are now 0\.29\.0/);
  out = await registered.tap({});
  assert.equal(out.content.length, 2, "on every result while it holds");
});

test("a server that stops answering takes an earlier notice with it", async () => {
  const r = rig({ running: "0.29.0", onDisk: "0.29.0", server: "0.28.0" });
  assert.ok(await r.check());
  r.server = undefined;
  r.instance = "9110 ";
  assert.equal(await r.check(), undefined);
});

test("markStale costs one check, not one per call", async () => {
  const r = rig();
  await r.check();
  r.watch.markStale();
  await r.check();
  await r.check();
  assert.equal(r.asked, 2);
});

test("a notice about one server is not shown once another is current", async () => {
  // use_remote's own answer, or a restart not yet checked (review).
  const r = rig({ running: "0.29.0", onDisk: "0.29.0", server: "0.28.0" });
  assert.ok(await r.check());
  r.instance = "romulus ";
  assert.equal(r.watch.notice(), undefined);
  r.instance = "9110 1:a";
  assert.ok(r.watch.notice(), "and back again, the same server's notice stands");
});

test("a check that got no answer is made again at the next call", async () => {
  // state.json is written before the server listens (review).
  const r = rig();
  r.server = undefined;
  await r.check();
  r.server = "0.29.0";
  r.onDisk = "0.29.0";
  assert.match(await r.check(), /are now 0\.29\.0/);
  assert.equal(r.asked, 2);
});

test("a restart during a check waits for it rather than starting a second", async () => {
  const r = rig();
  let open;
  r.gate = new Promise((resolve) => { open = resolve; });
  r.watch.refreshIfDue();
  r.watch.markStale();
  r.instance = "9110 2:b";
  r.watch.refreshIfDue();
  assert.equal(r.asked, 1, "the guard, not the interval, held it");
  open();
  await r.watch.settled();
  r.gate = null;
  r.watch.refreshIfDue();
  await r.watch.settled();
  assert.equal(r.asked, 2, "and the restart is checked once the first is done");
});

test("after a downgrade the advice is still to reconnect, without calling it an update", () => {
  const n = skewNotice("0.29.0-beta.1", "0.28.0", "0.28.0");
  assert.match(n, /reconnect/);
  assert.doesNotMatch(n, /updated|added/);
});
