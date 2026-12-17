// Runs against the compiled output: `npm run build && npm test`.
// #564: the watch as this MCP builds it, end to end against a fake quern, one
// process per scenario (HOME and the held session are per process).
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { test } from "node:test";

function run(scenario) {
  const script = new URL("./version-skew-wiring.mjs", import.meta.url).pathname;
  return new Promise((resolve, reject) => {
    execFile(process.execPath, [script, scenario], { timeout: 30_000 }, (err, stdout, stderr) => {
      try {
        resolve(JSON.parse(String(stdout).trim().split("\n").pop()));
      } catch {
        reject(new Error(`${scenario}: ${err?.message ?? ""}\n${stdout}\n${stderr}`));
      }
    });
  });
}

test("a restart in state.json is seen, and the wrapper on disk is read for the advice", async () => {
  const r = await run("restart");
  assert.equal(r.before, null);
  assert.equal(r.sameInstance, null, "nothing said it restarted, so not asked yet");
  // The server matches the package.json on disk, not this process: so the
  // advice is to reconnect, which only reading the disk can tell.
  assert.match(r.afterRestart, new RegExp(`installed files are now ${r.onDisk.replace(/\./g, "\\.")}`));
  assert.match(r.afterRestart, /reconnect/);
  assert.doesNotMatch(r.afterRestart, /quern update/);
});

test("the held session attaching again makes the next call check", async () => {
  const r = await run("reattach");
  assert.equal(r.before, null);
  assert.match(r.afterReattach ?? "", /reconnect/);
});
