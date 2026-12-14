// Where the Mini App gets its data, and how it talks back to the Mac (see DEPLOY.md).
//
// Inside Telegram (Telegram.WebApp.initData is non-empty): GET /api/state and POST /api/command
// on Vercel, authenticated with `Authorization: tma <initData>` (checked server-side with the
// bot token; only the owner's account is served). Elsewhere (local preview in a browser):
// the static file data/state.json, or the file named by ?data=, and commands are unavailable.
//
//   window.FP_REMOTE.loadState()      -> Promise<state>   (DATA_FORMAT.md)
//   window.FP_REMOTE.sendCommand(cmd) -> Promise<{ok, queued}>
//     cmd = {cmd: "mark", match_id, action: "placed"|"skipped"|"undo", outcome?, odds?, stake?}
//         | {cmd: "refresh"}
//   window.FP_REMOTE.remote           -> true when talking to Vercel
// Errors are Error objects with a Ukrainian message and `.status` (HTTP status, 0 = network).
(function () {
  "use strict";
  const tg = (window.Telegram && window.Telegram.WebApp) || null;
  const initData = (tg && typeof tg.initData === "string" && tg.initData) || "";
  const REMOTE = initData.length > 0;
  const LOCAL_URL = new URLSearchParams(location.search).get("data") || "data/state.json";
  const TIMEOUT_MS = 15000;

  function fail(message, status) {
    const err = new Error(message);
    err.status = status;
    return err;
  }

  async function request(url, options) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), TIMEOUT_MS);
    let res;
    try {
      res = await fetch(url, Object.assign({ cache: "no-store", signal: ctrl.signal }, options));
    } catch (_) {
      throw fail("Немає з'єднання. Перевірте інтернет і спробуйте ще раз.", 0);
    } finally {
      clearTimeout(timer);
    }
    let body = null;
    try { body = await res.json(); } catch (_) { /* not JSON */ }
    if (!res.ok) throw fail((body && body.error) || `Помилка сервера (HTTP ${res.status}).`, res.status);
    if (!body || typeof body !== "object") throw fail("Сервер повернув не JSON.", res.status);
    return body;
  }

  function authHeaders(extra) {
    return Object.assign({ Authorization: "tma " + initData }, extra || {});
  }

  // One command at a time: /api/command appends with read-modify-write, so two requests in
  // flight together (e.g. "Поставив" then "Скасувати" at once) would both get 202 while one
  // of them is lost.
  let commandChain = Promise.resolve();

  window.FP_REMOTE = {
    remote: REMOTE,
    loadState() {
      if (!REMOTE) return request(LOCAL_URL);
      return request("/api/state", { headers: authHeaders() });
    },
    sendCommand(cmd) {
      if (!REMOTE) return Promise.reject(fail("Команди працюють лише в застосунку в Telegram.", 0));
      const send = () => request("/api/command", {
        method: "POST",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify(cmd),
      });
      const result = commandChain.then(send, send);
      commandChain = result.catch(() => {});
      return result;
    },
  };
})();
