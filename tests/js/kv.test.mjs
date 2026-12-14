// node --test tests/js/*.test.mjs   (the Redis backend of api/_lib.js against a fake Upstash REST API)
import assert from "node:assert/strict";
import { cpSync, mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const REPO = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const dir = mkdtempSync(join(tmpdir(), "fp-kv-"));
cpSync(join(REPO, "api"), join(dir, "api"), { recursive: true });
writeFileSync(join(dir, "package.json"), '{"type": "module"}');
for (const name of ["@vercel/blob", "@vercel/functions"]) {
  const root = join(dir, "node_modules", ...name.split("/"));
  mkdirSync(root, { recursive: true });
  writeFileSync(join(root, "package.json"), JSON.stringify({ name, type: "module", main: "index.js" }));
  writeFileSync(join(root, "index.js"), `
    export async function put() { throw new Error("blob must not be used when Redis is configured"); }
    export async function get() { throw new Error("blob must not be used when Redis is configured"); }
    export function getCache() { return { get: async () => null, set: async () => {} }; }
    export function waitUntil() {}`);
}

const db = new Map();
const calls = [];
function run([op, key, ...args]) {
  if (op === "SET") { db.set(key, args[0]); return { result: "OK" }; }
  if (op === "GET") return { result: db.has(key) ? db.get(key) : null };
  if (op === "RPUSH") { const l = db.get(key) || []; l.push(...args); db.set(key, l); return { result: l.length }; }
  if (op === "LRANGE") return { result: [...(db.get(key) || [])] };
  if (op === "LTRIM") { const l = db.get(key) || []; db.set(key, l.slice(Number(args[0]))); return { result: "OK" }; }
  if (op === "EXPIRE") return { result: 1 };
  return { error: "unknown command" };
}
globalThis.fetch = async (url, init) => {
  if (String(url).endsWith("/api/bot")) return new Response("{}"); // kickBot
  const body = JSON.parse(init.body);
  calls.push({ url, auth: init.headers.Authorization, cmd: body });
  if (url.endsWith("/multi-exec")) return Response.json(body.map(run));
  const out = run(body);
  return Response.json(out, { status: out.error ? 400 : 200 });
};
process.env.KV_REST_API_URL = "https://fake.upstash.io/";
process.env.KV_REST_API_TOKEN = "tok";
const lib = await import(join(dir, "api", "_lib.js"));

test("Redis round trip uses a prefixed key and the bearer token", async () => {
  assert.equal(await lib.readJson("state/state.json"), null);
  await lib.writeJson("state/state.json", { a: 1, s: "ї" });
  assert.deepEqual(await lib.readJson("state/state.json", { fresh: true }), { a: 1, s: "ї" });
  assert.ok(db.has("football-predictor:state/state.json"));
  assert.ok(calls.every((c) => c.url.startsWith("https://fake.upstash.io") && c.auth === "Bearer tok"));
});

test("a Redis error surfaces instead of returning stale data", async () => {
  const saved = globalThis.fetch;
  globalThis.fetch = async () => Response.json({ error: "WRONGPASS" }, { status: 401 });
  await assert.rejects(lib.readJson("state/state.json"), /WRONGPASS/);
  globalThis.fetch = saved;
});

test("commands are appended atomically, never read-modify-written", async () => {
  const { COMMAND_TTL_S, MAX_QUEUE } = await import(join(dir, "api", "_commands.js"));
  const now = Math.floor(Date.now() / 1000);
  calls.length = 0;
  // Two taps in quick succession: both land, in order, without a SET of the whole queue.
  await Promise.all([
    lib.pushCommand({ id: "a", cmd: "mark", ts: now }, now),
    lib.pushCommand({ id: "b", cmd: "mark", ts: now }, now),
  ]);
  const ids = (await lib.readQueue()).commands.map((c) => c.id).sort();
  assert.deepEqual(ids, ["a", "b"]);
  assert.ok(!calls.some((c) => Array.isArray(c.cmd) && c.cmd[0] === "SET"));
  const tx = calls.filter((c) => c.url.endsWith("/multi-exec"));
  assert.equal(tx.length, 2);
  assert.deepEqual(tx[0].cmd.map((c) => c[0]), ["RPUSH", "LTRIM", "EXPIRE"]);
  assert.ok(Number(tx[0].cmd[2][2]) > COMMAND_TTL_S.mark);
  assert.ok(db.has("football-predictor:queue/commands"));
  // A full queue of live commands refuses more.
  db.set("football-predictor:queue/commands",
    Array.from({ length: MAX_QUEUE }, (_, i) => JSON.stringify({ id: `c${i}`, cmd: "mark", ts: now })));
  await assert.rejects(lib.pushCommand({ id: "x", cmd: "refresh", ts: now }, now), (e) => e.status === 429);
});

test("a failed transaction is an error, not a silent drop", async () => {
  const saved = globalThis.fetch;
  globalThis.fetch = async (url) => url.endsWith("/multi-exec")
    ? Response.json([{ result: 1 }, { error: "ERR boom" }, { result: 1 }])
    : Response.json({ result: [] });
  await assert.rejects(lib.pushCommand({ id: "y", cmd: "refresh", ts: 1 }, 1), /boom/);
  globalThis.fetch = saved;
});
