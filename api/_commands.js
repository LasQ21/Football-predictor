// Commands from the Mini App to the Mac: validation and the queue (pure, no Blob access).
//
// The queue is one Blob, {commands: [{id, ts, by, cmd, ...payload}]}, oldest first. The Mac
// runs every command it has not run yet (it remembers ids) and only while fresh, so a stale
// refresh never fires. Keep the TTLs in sync with football_predictor/webapp/relay.py.
export const COMMAND_TTL_S = { refresh: 600, mark: 12 * 3600 };
export const MAX_QUEUE = 50;
export const MAX_BODY_BYTES = 2048;
const MATCH_ID = /^[A-Z0-9]{1,5}-\d{4}-\d{8}-[^\u0000-\u001f\u007f]{3,100}$/;

export class CommandError extends Error {
  constructor(message, status = 400) { super(message); this.status = status; }
}

function number(v, lo, hi, what) {
  if (typeof v !== "number" || !Number.isFinite(v) || v < lo || v > hi) {
    throw new CommandError(`${what}: число від ${lo} до ${hi}`);
  }
  return v;
}

/** A clean command from an untrusted body; throws CommandError (HTTP 400). Unknown keys are dropped. */
export function validateCommand(body) {
  if (!body || typeof body !== "object" || Array.isArray(body)) throw new CommandError("очікується JSON-об'єкт");
  if (body.cmd === "refresh") return { cmd: "refresh" };
  if (body.cmd !== "mark") throw new CommandError("невідома команда");
  const { match_id: matchId, action } = body;
  if (typeof matchId !== "string" || !MATCH_ID.test(matchId)) throw new CommandError("неправильний match_id");
  if (!["placed", "skipped", "undo"].includes(action)) throw new CommandError("action: placed, skipped або undo");
  const out = { cmd: "mark", match_id: matchId, action };
  if (action !== "placed") return out;
  if (body.outcome != null) {
    if (!["h", "d", "a"].includes(body.outcome)) throw new CommandError("outcome: h, d або a");
    out.outcome = body.outcome;
  }
  if (body.odds != null) out.odds = number(body.odds, 1.01, 1000, "odds");
  if (body.stake != null) out.stake = number(body.stake, 0.01, 1_000_000, "stake");
  return out;
}

/** Commands still worth running at `now` (seconds). */
export function liveCommands(queue, now) {
  const list = (queue && Array.isArray(queue.commands)) ? queue.commands : [];
  return list.filter((c) => c && typeof c.ts === "number" && now - c.ts <= (COMMAND_TTL_S[c.cmd] ?? 0));
}

/** The queue with `command` appended (expired ones dropped); throws 429 when it is full. */
export function enqueue(queue, command, now) {
  const commands = liveCommands(queue, now);
  if (commands.length >= MAX_QUEUE) throw new CommandError("Забагато команд: Mac їх ще не забрав. Спробуйте пізніше.", 429);
  return { commands: [...commands, command] };
}

/** Commands the Mac has not reported as done (for the app's "waiting for the Mac" state). */
export function pendingCommands(queue, state, now) {
  const done = new Set(((state && state.commands_done) || []).map((c) => c && c.id));
  return liveCommands(queue, now).filter((c) => !done.has(c.id));
}
