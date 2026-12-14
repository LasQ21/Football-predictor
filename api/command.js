// POST /api/command: queue a command from the Mini App for the bot (owner only).
//   {"cmd": "mark", "match_id": "...", "action": "placed"|"skipped"|"undo", "outcome"?, "odds"?, "stake"?}
//   {"cmd": "refresh"}
// The cloud bot (api/bot.py) is woken right away and runs it; a Mac bot, if one runs instead,
// picks it up within ~1 minute.
import { randomUUID } from "node:crypto";
import { guard, json, kickBot, pushCommand, userFrom } from "./_lib.js";
import { CommandError, MAX_BODY_BYTES, validateCommand } from "./_commands.js";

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
    await pushCommand(command, now);
    kickBot(request);
    return json({ ok: true, queued: command }, 202);
  });
}
