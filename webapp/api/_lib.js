// Shared by the API routes: storage (Redis or Blob), responses and request authentication.
import { get, put } from "@vercel/blob";
import { getCache } from "@vercel/functions";
import { AuthError, checkAgent, telegramUser } from "./_auth.js";
import { CommandError } from "./_commands.js";

export const STATE = "state/state.json";
export const COMMANDS = "state/commands.json";
const SEEN = "football-predictor:agent-seen";
const MAX_PUSH_BYTES = 4 * 1024 * 1024; // Vercel functions accept at most 4.5 MB

// Heartbeat in the runtime cache (not Blob: no write quota). The Mac polls every 30 s, so a
// stale or missing value means it is asleep or offline. Ephemeral: may be evicted.
export async function markAgentSeen() {
  try {
    await getCache().set(SEEN, Math.floor(Date.now() / 1000), { ttl: 6 * 3600 });
  } catch (err) {
    console.error("heartbeat", err); // the app falls back to generated_at
  }
}

export async function agentSeen() {
  try { return (await getCache().get(SEEN)) ?? null; } catch { return null; }
}

export function env(name) {
  const v = process.env[name];
  if (!v) throw new Error(`${name} is not configured`);
  return v;
}

export function json(body, status = 200) {
  return Response.json(body, { status, headers: { "Cache-Control": "no-store" } });
}

/** The owner, from `Authorization: tma <initData>`; throws AuthError otherwise. */
export function userFrom(request) {
  const [scheme, data] = (request.headers.get("authorization") || "").split(/ (.*)/s);
  if (scheme !== "tma") throw new AuthError("Відкрийте застосунок через бота.");
  return telegramUser(data, { botToken: env("TG_BOT"), chatId: env("TG_CHAT_ID") });
}

/** The body of a request the Mac signed; throws AuthError otherwise. */
export async function agentBody(request) {
  const body = await request.text();
  if (body.length > MAX_PUSH_BYTES) throw new CommandError("too large", 413);
  checkAgent({
    method: request.method, path: new URL(request.url).pathname, body,
    ts: request.headers.get("x-agent-ts"), sig: request.headers.get("x-agent-sig"),
    publicKeyB64: env("AGENT_PUBLIC_KEY"),
  });
  return body;
}

// Storage: Upstash Redis over REST when KV_REST_API_URL/KV_REST_API_TOKEN are set (no per-month
// write quota worth worrying about: 500k commands on the free plan), else a private Vercel Blob.
// Redis keys are prefixed so the store can be shared with other projects.
const KV_PREFIX = "football-predictor:";

function kv() {
  const url = process.env.KV_REST_API_URL, token = process.env.KV_REST_API_TOKEN;
  return url && token ? { url: url.replace(/\/$/, ""), token } : null;
}

async function kvCall(cfg, command) {
  const res = await fetch(cfg.url, {
    method: "POST",
    headers: { Authorization: `Bearer ${cfg.token}`, "Content-Type": "application/json" },
    body: JSON.stringify(command),
  });
  const out = await res.json().catch(() => ({}));
  if (!res.ok || out.error) throw new Error(`redis ${command[0]}: ${out.error || res.status}`);
  return out.result;
}

/** A stored JSON value, or null. For Blob, `fresh` bypasses the CDN cache (read-modify-write);
 *  cached reads cost no Blob operations and see an overwrite within ~60 s. */
export async function readJson(pathname, { fresh = false } = {}) {
  const cfg = kv();
  if (cfg) {
    const raw = await kvCall(cfg, ["GET", KV_PREFIX + pathname]);
    return raw == null ? null : JSON.parse(raw);
  }
  const res = await get(pathname, { access: "private", useCache: !fresh });
  if (!res || res.statusCode !== 200) return null;
  return JSON.parse(await new Response(res.stream).text());
}

export function writeJson(pathname, value) {
  const body = typeof value === "string" ? value : JSON.stringify(value);
  const cfg = kv();
  if (cfg) return kvCall(cfg, ["SET", KV_PREFIX + pathname, body]);
  return put(pathname, body, {
    access: "private", allowOverwrite: true, addRandomSuffix: false,
    contentType: "application/json", cacheControlMaxAge: 86400,
  });
}

export async function guard(fn) {
  try {
    return await fn();
  } catch (err) {
    if (err instanceof AuthError) return json({ error: err.message }, 401);
    if (err instanceof CommandError) return json({ error: err.message }, err.status);
    console.error(err);
    return json({ error: "server error" }, 500);
  }
}
