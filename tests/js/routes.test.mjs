// node --test tests/js   (the API routes end to end, with in-memory stand-ins for
// @vercel/blob and @vercel/functions; the real packages are only installed on Vercel)
import assert from "node:assert/strict";
import { createHash, createHmac, createPrivateKey, createPublicKey, sign } from "node:crypto";
import { cpSync, mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const REPO = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const dir = mkdtempSync(join(tmpdir(), "fp-api-"));
cpSync(join(REPO, "api"), join(dir, "api"), { recursive: true });
writeFileSync(join(dir, "package.json"), '{"type": "module"}');
function fakePackage(name, source) {
  const root = join(dir, "node_modules", ...name.split("/"));
  mkdirSync(root, { recursive: true });
  writeFileSync(join(root, "package.json"), JSON.stringify({ name, type: "module", main: "index.js" }));
  writeFileSync(join(root, "index.js"), source);
}
fakePackage("@vercel/blob", `
  export const store = globalThis.__blob ??= new Map();
  export async function put(pathname, body, opts) {
    if (opts.access !== "private" || !opts.allowOverwrite || opts.addRandomSuffix !== false) throw new Error("bad put options");
    store.set(pathname, String(body)); return { pathname };
  }
  export async function get(pathname, opts) {
    if (opts.access !== "private") throw new Error("bad get options");
    if (!store.has(pathname)) return null;
    return { statusCode: 200, stream: new Response(store.get(pathname)).body };
  }`);
fakePackage("@vercel/functions", `
  const cache = globalThis.__cache ??= new Map();
  export function getCache() { return { get: async (k) => cache.get(k), set: async (k, v) => { cache.set(k, v); } }; }
  export function waitUntil(p) { (globalThis.__waited ??= []).push(p); }`);

// Wake-ups of the cloud bot (kickBot): recorded, never sent.
const kicks = [];
globalThis.fetch = async (url, init) => {
  kicks.push({ url: String(url), method: init?.method });
  return new Response("{}");
};

// Secrets of this test only.
const TOKEN = "123456:TEST-token", CHAT = "4242";
const seed = Buffer.from([...Array(32).keys()]); // the key tests/test_relay.py uses
const pubRaw = Buffer.from("A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg=", "base64");
const agentKey = createPrivateKey({ key: { kty: "OKP", crv: "Ed25519", d: seed.toString("base64url"), x: pubRaw.toString("base64url") }, format: "jwk" });
assert.ok(createPublicKey(agentKey).export({ format: "jwk" }).x === pubRaw.toString("base64url"));
Object.assign(process.env, { TG_BOT: TOKEN, TG_CHAT_ID: CHAT, AGENT_PUBLIC_KEY: pubRaw.toString("base64") });

const state = await import(join(dir, "api", "state.js"));
const command = await import(join(dir, "api", "command.js"));
const push = await import(join(dir, "api", "agent", "push.js"));
const agentCommand = await import(join(dir, "api", "agent", "command.js"));
const BASE = "https://fp.example";

function initData(userId = CHAT) {
  const fields = { auth_date: String(Math.floor(Date.now() / 1000) - 5), user: JSON.stringify({ id: Number(userId) }) };
  const check = Object.keys(fields).sort().map((k) => `${k}=${fields[k]}`).join("\n");
  const secret = createHmac("sha256", "WebAppData").update(TOKEN).digest();
  return new URLSearchParams({ ...fields, hash: createHmac("sha256", secret).update(check).digest("hex") }).toString();
}
const app = (path, init = {}, user = CHAT) => new Request(BASE + path, { ...init, headers: { ...(init.headers || {}), Authorization: `tma ${initData(user)}` } });
function agent(method, path, body = "") {
  const ts = String(Math.floor(Date.now() / 1000));
  const msg = `${ts}\n${method}\n${path}\n${createHash("sha256").update(body).digest("hex")}`;
  const sig = sign(null, Buffer.from(msg), agentKey).toString("base64");
  return new Request(BASE + path, { method, body: method === "GET" ? undefined : body, headers: { "X-Agent-Ts": ts, "X-Agent-Sig": sig } });
}
const MID = "E0-2627-20261219-Brentford-Ipswich";

test("the whole round trip: app -> queue -> Mac -> push -> app", async () => {
  assert.equal((await state.GET(new Request(BASE + "/api/state"))).status, 401);
  assert.equal((await state.GET(app("/api/state", {}, "7"))).status, 401);
  assert.equal((await state.GET(app("/api/state"))).status, 404); // nothing pushed yet
  assert.deepEqual(kicks.splice(0), [{ url: BASE + "/api/bot", method: "POST" }]); // first run

  const body = JSON.stringify({ cmd: "mark", match_id: MID, action: "placed", outcome: "h", odds: 1.7, stake: 100 });
  const res = await command.POST(app("/api/command", { method: "POST", body }));
  assert.equal(res.status, 202);
  const { queued } = await res.json();
  assert.equal(queued.by, 4242);
  assert.deepEqual(kicks.splice(0), [{ url: BASE + "/api/bot", method: "POST" }]); // runs it now
  assert.equal((await command.POST(app("/api/command", { method: "POST", body: '{"cmd":"kill"}' }))).status, 400);
  assert.equal((await command.POST(app("/api/command", { method: "POST", body: "nope" }))).status, 400);
  assert.equal((await command.POST(app("/api/command", { method: "POST", body }, "7"))).status, 401);

  // The Mac polls (signed) and sees the command; unsigned or tampered polls are refused.
  assert.equal((await agentCommand.GET(new Request(BASE + "/api/agent/command"))).status, 401);
  const polled = await (await agentCommand.GET(agent("GET", "/api/agent/command"))).json();
  assert.deepEqual(polled.commands.map((c) => c.id), [queued.id]);

  // It pushes the new state; the app sees it, with the command still pending until reported.
  const snap = { schema_version: 1, upcoming: [], my_bets: { summary: { n_placed: 1 } }, commands_done: [] };
  const pushReq = agent("POST", "/api/agent/push", JSON.stringify(snap));
  assert.equal((await push.POST(pushReq)).status, 200);
  let data = await (await state.GET(app("/api/state"))).json();
  assert.equal(data.my_bets.summary.n_placed, 1);
  assert.deepEqual(data.pending_commands.map((c) => c.id), [queued.id]);
  assert.equal(typeof data.agent_seen, "number");

  const done = { ...snap, commands_done: [{ id: queued.id, status: "done" }] };
  assert.equal((await push.POST(agent("POST", "/api/agent/push", JSON.stringify(done)))).status, 200);
  data = await (await state.GET(app("/api/state"))).json();
  assert.deepEqual(data.pending_commands, []);
});

test("/api/state wakes the bot only when there is work: pending commands or old data", async () => {
  const { commands_done } = await (await state.GET(app("/api/state"))).json(); // earlier test's
  const fresh = { schema_version: 1, upcoming: [], commands_done, generated_at: new Date().toISOString() };
  assert.equal((await push.POST(agent("POST", "/api/agent/push", JSON.stringify(fresh)))).status, 200);
  kicks.splice(0);
  await state.GET(app("/api/state"));
  assert.deepEqual(kicks, []); // fresh, nothing queued
  const old = { ...fresh, generated_at: new Date(Date.now() - 31 * 60 * 1000).toISOString() };
  assert.equal((await push.POST(agent("POST", "/api/agent/push", JSON.stringify(old)))).status, 200);
  await state.GET(app("/api/state"));
  assert.equal(kicks.splice(0).length, 1);
});

test("pushes must be signed and look like a state.json", async () => {
  const forged = agent("POST", "/api/agent/push", '{"schema_version": 1}');
  const tampered = new Request(forged.url, { method: "POST", body: '{"schema_version": 1, "x": 1}', headers: forged.headers });
  assert.equal((await push.POST(tampered)).status, 401);
  assert.equal((await push.POST(agent("POST", "/api/agent/push", '{"hello": 1}'))).status, 400);
  assert.equal((await push.POST(agent("POST", "/api/agent/push", "not json"))).status, 400);
});
