// One scenario per process for version-skew-wiring.test.mjs: the real
// quernSkewWatch against a fake quern -- its /health, its state.json in a temp
// HOME, its held-session socket -- with nothing faked inside the MCP.
// Prints one JSON line of what happened.
import { createHash } from "node:crypto";
import { createServer } from "node:http";
import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const scenario = process.argv[2];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const onDisk = JSON.parse(readFileSync(new URL("../package.json", import.meta.url), "utf-8")).version;

let version = onDisk;
let sockets = 0;
const srv = createServer((req, res) => {
  const route = `${req.method} ${req.url.split("?")[0]}`;
  const body = route === "GET /health" ? { status: "ok", version }
    : route === "POST /api/v1/sessions" ? { resume_token: "t", id: "agent-1", resumed: false }
    : {};
  res.writeHead(200, { "content-type": "application/json" });
  res.end(JSON.stringify(body));
});
srv.on("upgrade", (req, sock) => {
  const accept = createHash("sha1")
    .update(req.headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest("base64");
  sock.write("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n" +
    `Sec-WebSocket-Accept: ${accept}\r\n\r\n`);
  const payload = Buffer.from(JSON.stringify({ event: "attached" }));
  sock.write(Buffer.concat([Buffer.from([0x81, payload.length]), payload]));
  sock.on("data", () => {});
  sock.on("error", () => {});
  // The first connection drops, as it does when the server restarts.
  if (scenario === "reattach" && ++sockets === 1) setTimeout(() => sock.destroy(), 300);
});
await new Promise((ok) => srv.listen(0, "127.0.0.1", ok));

const home = mkdtempSync(join(tmpdir(), "quern-skew-"));
mkdirSync(join(home, ".quern"));
const state = (pid) => writeFileSync(join(home, ".quern", "state.json"), JSON.stringify({
  pid, server_port: srv.address().port, started_at: `start-${pid}`, api_key: "k",
}));
state(1);
process.env.HOME = home;
process.env.QUERN_SESSION = "agent-1";
delete process.env.QUERN_SERVER_URL;
delete process.env.QUERN_DEBUG_SERVER_URL;
delete process.env.QUERN_REMOTE;

const DIST = new URL("../dist/", import.meta.url).href;
const { quernSkewWatch } = await import(`${DIST}version-skew.js`);
const held = await import(`${DIST}held-session.js`);
const check = async (watch) => {
  watch.refreshIfDue();
  await watch.settled();
  return watch.notice() ?? null;
};
const result = { onDisk };

// This process started on an older version than the one installed and served.
const watch = quernSkewWatch("0.0.1-old");
if (scenario === "restart") {
  version = "0.0.1-old";
  result.before = await check(watch);
  // quern update: the server restarts on the installed version.
  version = onDisk;
  result.sameInstance = await check(watch);
  state(2);
  result.afterRestart = await check(watch);
} else if (scenario === "reattach") {
  version = "0.0.1-old";
  held.startHeldSession();
  for (let i = 0; i < 50 && held.heldSessionState().state !== "live"; i++) await sleep(50);
  result.before = await check(watch);
  // The server restarts on the new version; state.json is not read here,
  // only the held session sees it.
  version = onDisk;
  await sleep(2500);
  result.afterReattach = await check(watch);
  held.stopHeldSession();
}
console.log(JSON.stringify(result));
setTimeout(() => process.exit(0), 100);
