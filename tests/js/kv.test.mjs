// node --test tests/js/*.test.mjs   (the Redis backend of api/_lib.js against a fake Upstash REST API)
import assert from "node:assert/strict";
import { cpSync, mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const WEBAPP = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "webapp");
const dir = mkdtempSync(join(tmpdir(), "fp-kv-"));
cpSync(join(WEBAPP, "api"), join(dir, "api"), { recursive: true });
writeFileSync(join(dir, "package.json"), '{"type": "module"}');
for (const name of ["@vercel/blob", "@vercel/functions"]) {
  const root = join(dir, "node_modules", ...name.split("/"));
  mkdirSync(root, { recursive: true });
  writeFileSync(join(root, "package.json"), JSON.stringify({ name, type: "module", main: "index.js" }));
  writeFileSync(join(root, "index.js"), `
    export async function put() { throw new Error("blob must not be used when Redis is configured"); }
    export async function get() { throw new Error("blob must not be used when Redis is configured"); }
    export function getCache() { return { get: async () => null, set: async () => {} }; }`);
}

const db = new Map();
const calls = [];
globalThis.fetch = async (url, init) => {
  calls.push({ url, auth: init.headers.Authorization, cmd: JSON.parse(init.body) });
  const [op, key, value] = JSON.parse(init.body);
  if (op === "SET") { db.set(key, value); return Response.json({ result: "OK" }); }
  if (op === "GET") return Response.json({ result: db.has(key) ? db.get(key) : null });
  return Response.json({ error: "unknown command" }, { status: 400 });
};
process.env.KV_REST_API_URL = "https://fake.upstash.io/";
process.env.KV_REST_API_TOKEN = "tok";
const lib = await import(join(dir, "api", "_lib.js"));

test("Redis round trip uses a prefixed key and the bearer token", async () => {
  assert.equal(await lib.readJson("state/state.json"), null);
  await lib.writeJson("state/state.json", { a: 1, s: "ї" });
  assert.deepEqual(await lib.readJson("state/state.json", { fresh: true }), { a: 1, s: "ї" });
  assert.ok(db.has("football-predictor:state/state.json"));
  assert.ok(calls.every((c) => c.url === "https://fake.upstash.io" && c.auth === "Bearer tok"));
});

test("a Redis error surfaces instead of returning stale data", async () => {
  const saved = globalThis.fetch;
  globalThis.fetch = async () => Response.json({ error: "WRONGPASS" }, { status: 401 });
  await assert.rejects(lib.readJson("state/state.json"), /WRONGPASS/);
  globalThis.fetch = saved;
});
