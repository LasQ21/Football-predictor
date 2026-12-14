// Who may call the API (files starting with _ are not routes on Vercel). Pure: node:crypto only.
//
// The bot runs on a Mac with no inbound connections, so Vercel is a relay: the Mac pushes
// state.json here and polls for commands; both live in a private Blob store.
//   - Mini App requests carry Telegram's initData; it is checked with the bot token
//     (HMAC-SHA256, https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app),
//     must be fresh, and its user must be the owner (TG_CHAT_ID).
//   - The Mac signs its requests with its own Ed25519 key; Vercel has only the public half.
import { createHash, createHmac, createPublicKey, timingSafeEqual, verify } from "node:crypto";

export const INIT_MAX_AGE_S = 24 * 3600;
const INIT_FUTURE_SKEW_S = 60;
const AGENT_MAX_SKEW_S = 300;

export class AuthError extends Error {}

/** The Telegram user who opened the Mini App, if initData is genuine, fresh and the owner's. */
export function telegramUser(initData, { botToken, chatId, now = Date.now() / 1000, maxAgeS = INIT_MAX_AGE_S }) {
  if (!initData || typeof initData !== "string") throw new AuthError("Відкрийте застосунок через бота.");
  if (!botToken || !chatId) throw new Error("TG_BOT and TG_CHAT_ID must be configured");
  const params = new URLSearchParams(initData);
  const hash = params.get("hash") || "";
  if (!/^[0-9a-f]{64}$/.test(hash)) throw new AuthError("Немає підпису Telegram.");
  const pairs = [...params].filter(([k]) => k !== "hash");
  const keys = pairs.map(([k]) => k);
  if (new Set(keys).size !== keys.length || params.getAll("hash").length !== 1) {
    throw new AuthError("Неправильні дані Telegram.");
  }
  const check = pairs
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    .map(([k, v]) => `${k}=${v}`)
    .join("\n");
  const secret = createHmac("sha256", "WebAppData").update(botToken).digest();
  const expected = createHmac("sha256", secret).update(check).digest();
  if (!timingSafeEqual(expected, Buffer.from(hash, "hex"))) throw new AuthError("Підпис Telegram не збігається.");
  const authDate = Number(params.get("auth_date"));
  const age = now - authDate;
  if (!Number.isFinite(authDate) || !(age < maxAgeS) || age < -INIT_FUTURE_SKEW_S) {
    throw new AuthError("Сесія застаріла. Закрийте й знову відкрийте застосунок.");
  }
  let user;
  try { user = JSON.parse(params.get("user")); } catch { user = null; }
  if (!user || String(user.id) !== String(chatId)) throw new AuthError("Цей застосунок належить іншому акаунту.");
  return user;
}

function ed25519Key(raw) {
  return createPublicKey({ key: { kty: "OKP", crv: "Ed25519", x: raw.toString("base64url") }, format: "jwk" });
}

/** Throws unless the Mac signed `${ts}\n${METHOD}\n${path}\n${sha256hex(body)}` with its key
 *  (football_predictor.webapp.relay.sign) within AGENT_MAX_SKEW_S of now. */
export function checkAgent({ method, path, body, ts, sig, publicKeyB64, now = Date.now() / 1000 }) {
  if (!ts || !sig) throw new AuthError("unsigned");
  if (!/^\d{1,12}$/.test(String(ts))) throw new AuthError("bad timestamp");
  if (Math.abs(now - Number(ts)) > AGENT_MAX_SKEW_S) throw new AuthError("stale signature");
  const raw = Buffer.from(publicKeyB64 || "", "base64");
  if (raw.length !== 32) throw new Error("AGENT_PUBLIC_KEY must be a base64 Ed25519 public key");
  const signature = Buffer.from(sig, "base64");
  if (signature.length !== 64) throw new AuthError("bad signature");
  const digest = createHash("sha256").update(body ?? "").digest("hex");
  const msg = `${ts}\n${method}\n${path}\n${digest}`;
  if (!verify(null, Buffer.from(msg), ed25519Key(raw), signature)) throw new AuthError("bad signature");
}
