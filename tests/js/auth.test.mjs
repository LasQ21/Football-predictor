// node --test tests/js   (the Vercel API's auth: webapp/api/_auth.js)
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { test } from "node:test";
import { AuthError, INIT_MAX_AGE_S, checkAgent, telegramUser } from "../../webapp/api/_auth.js";

const TOKEN = "123456:TEST-token_for-unit-tests", CHAT = "4242", NOW = 1_792_665_000;

// initData exactly as Telegram builds it: hash = HMAC(HMAC("WebAppData", token), check string).
function initData({ userId = CHAT, authDate = NOW - 60, token = TOKEN, tamper = false, extra = {} } = {}) {
  const fields = {
    auth_date: String(authDate), query_id: "AAHdF6IQAAAAAN0XohDhrOrc",
    user: JSON.stringify({ id: Number(userId), first_name: "Б", username: "owner" }),
    signature: "ed25519-sig-is-covered-by-the-hash-too", ...extra,
  };
  const check = Object.keys(fields).sort().map((k) => `${k}=${fields[k]}`).join("\n");
  const secret = createHmac("sha256", "WebAppData").update(token).digest();
  const hash = createHmac("sha256", secret).update(check).digest("hex");
  if (tamper) fields.auth_date = String(authDate + 1);
  return new URLSearchParams({ ...fields, hash }).toString();
}
const opts = { botToken: TOKEN, chatId: CHAT, now: NOW };

test("genuine initData returns the owner", () => {
  const user = telegramUser(initData(), opts);
  assert.equal(user.id, 4242);
  assert.equal(user.first_name, "Б");
});

test("initData just under the max age is accepted", () => {
  telegramUser(initData({ authDate: NOW - INIT_MAX_AGE_S + 5 }), opts);
});

for (const [name, data, error] of [
  ["tampered", initData({ tamper: true }), /Підпис/],
  ["signed with another bot's token", initData({ token: "999:other" }), /Підпис/],
  ["other user", initData({ userId: "7" }), /іншому акаунту/],
  ["expired", initData({ authDate: NOW - INIT_MAX_AGE_S - 1 }), /застаріла/],
  ["from the future", initData({ authDate: NOW + 3600 }), /застаріла/],
  ["empty", "", /через бота/],
  ["without hash", "auth_date=1&user=%7B%22id%22%3A4242%7D", /підпису/],
  ["with a malformed hash", "auth_date=1&hash=xyz", /підпису/],
]) {
  test(`rejects ${name} initData`, () => {
    assert.throws(() => telegramUser(data, opts), (err) => err instanceof AuthError && error.test(err.message));
  });
}

test("rejects duplicated fields even with a valid hash for the first copy", () => {
  const data = initData() + "&user=" + encodeURIComponent(JSON.stringify({ id: 4242 }));
  assert.throws(() => telegramUser(data, opts), AuthError);
});

test("rejects a user id smuggled via a field the hash does not cover", () => {
  const forged = new URLSearchParams(initData({ userId: "7" }));
  forged.set("user", JSON.stringify({ id: 4242 }));
  assert.throws(() => telegramUser(forged.toString(), opts), AuthError);
});

test("missing server config is a server error, not an auth pass", () => {
  assert.throws(() => telegramUser(initData(), { ...opts, botToken: "" }), (e) => !(e instanceof AuthError));
});

// Signed by football_predictor.webapp.relay.sign() with the key bytes 0..31
// (tests/test_relay.py checks the same vectors on the Python side).
const AGENT_PUB = "A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg=";
const push = {
  method: "POST", path: "/api/agent/push", body: '{"hello": "world"}', ts: "1792665000",
  sig: "ec1k0PgBn3wjNUYdOfa3u4hi/WuaLWLndqIt10mdegdKN5iIu7zM6zFueB1uJIob0cLnVaRAQ9D1dVQ576D3AA==",
  publicKeyB64: AGENT_PUB, now: 1792665010,
};
const poll = {
  method: "GET", path: "/api/agent/command", body: "", ts: "1792665000",
  sig: "DzsToRuHANYd2wjQvVquLLMZf9Nejnwd/AUtgUstOPbgISAsRpj8FpYoTlFX58+9MOvabfrSZBy4jbTfjad/DA==",
  publicKeyB64: AGENT_PUB, now: 1792665010,
};

test("accepts requests the Python agent signed", () => {
  checkAgent(push);
  checkAgent(poll);
});

test("rejects a changed body, method, path, stale time, other key or missing signature", () => {
  assert.throws(() => checkAgent({ ...push, body: '{"hello": "x"}' }), AuthError);
  assert.throws(() => checkAgent({ ...push, method: "PUT" }), AuthError);
  assert.throws(() => checkAgent({ ...push, path: "/api/agent/command" }), AuthError);
  assert.throws(() => checkAgent({ ...push, now: 1792665000 + 3600 }), AuthError);
  assert.throws(() => checkAgent({ ...push, ts: "1792665001" }), AuthError);
  assert.throws(() => checkAgent({ ...push, sig: "" }), AuthError);
  assert.throws(() => checkAgent({ ...push, sig: poll.sig }), AuthError);
  const other = Buffer.alloc(32, 7).toString("base64"); // some other public key
  assert.throws(() => checkAgent({ ...push, publicKeyB64: other }), AuthError);
});
