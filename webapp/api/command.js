// POST /api/command: queue a command from the Mini App for the Mac (owner only).
//   {"cmd": "mark", "match_id": "...", "action": "placed"|"skipped"|"undo", "outcome"?, "odds"?, "stake"?}
//   {"cmd": "refresh"}
// The Mac picks it up within ~1 minute (if awake) and pushes the new state back.
import { randomUUID } from "node:crypto";
import { COMMANDS, guard, json, readJson, userFrom, writeJson } from "./_lib.js";
import { CommandError, MAX_BODY_BYTES, enqueue, validateCommand } from "./_commands.js";

export function POST(request) {
  return guard(async () => {
    const user = userFrom(request);
    const text = await request.text();
    if (text.length > MAX_BODY_BYTES) throw new CommandError("too large", 413);
    let body;
    try { body = JSON.parse(text); } catch { throw new CommandError("очікується JSON"); }
    const cmd = validateCommand(body);
    const now = Math.floor(Date.now() / 1000);
    const command = { id: randomUUID(), ts: now, by: user.id, ...cmd };
    const queue = await readJson(COMMANDS, { fresh: true });
    await writeJson(COMMANDS, enqueue(queue, command, now));
    return json({ ok: true, queued: command }, 202);
  });
}
