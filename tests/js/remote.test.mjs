// node --test tests/js/*.test.mjs   (webapp/remote.js in a fake Telegram WebView)
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const SOURCE = readFileSync(
  join(dirname(fileURLToPath(import.meta.url)), "..", "..", "webapp", "remote.js"), "utf8");

function load(fetchImpl) {
  const window = { Telegram: { WebApp: { initData: "auth_date=1&hash=x" } } };
  vm.runInNewContext(SOURCE, {
    window, location: { search: "" }, fetch: fetchImpl, URLSearchParams, AbortController,
    setTimeout, clearTimeout, Promise, Object, Error, JSON,
  });
  return window.FP_REMOTE;
}

test("commands go out one at a time, in order, with the initData header", async () => {
  let inFlight = 0, maxInFlight = 0;
  const seen = [];
  const remote = load(async (url, opts) => {
    inFlight += 1; maxInFlight = Math.max(maxInFlight, inFlight);
    seen.push({ url, auth: opts.headers.Authorization, cmd: JSON.parse(opts.body).action });
    await new Promise((r) => setTimeout(r, 10));
    inFlight -= 1;
    if (JSON.parse(opts.body).action === "skipped") return new Response('{"error": "x"}', { status: 400 });
    return Response.json({ ok: true });
  });
  assert.equal(remote.remote, true);
  const sends = ["placed", "skipped", "undo"].map((action) =>
    remote.sendCommand({ cmd: "mark", match_id: "E0-2627-20261219-A-B", action }));
  const results = await Promise.allSettled(sends);
  assert.equal(maxInFlight, 1); // the server's queue append is read-modify-write
  assert.deepEqual(seen.map((s) => s.cmd), ["placed", "skipped", "undo"]);
  assert.ok(seen.every((s) => s.url === "/api/command" && s.auth === "tma auth_date=1&hash=x"));
  // a failed command rejects on its own and does not block the next one
  assert.deepEqual(results.map((r) => r.status), ["fulfilled", "rejected", "fulfilled"]);
  assert.equal(results[1].reason.status, 400);
});
