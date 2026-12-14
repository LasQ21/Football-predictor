// GET /api/state: the Mac's last pushed state.json, for the owner only (Telegram initData).
// Adds `pending_commands` (queued, not yet reported done by the Mac) and `agent_seen`
// (unix seconds of the Mac's last poll, or null).
import { pendingCommands } from "./_commands.js";
import { COMMANDS, STATE, agentSeen, guard, json, readJson, userFrom } from "./_lib.js";

export function GET(request) {
  return guard(async () => {
    userFrom(request);
    const [data, queue, seen] = await Promise.all([readJson(STATE), readJson(COMMANDS), agentSeen()]);
    if (!data) return json({ error: "Mac ще не надсилав даних. Запустіть бота (scripts/run_bot.py)." }, 404);
    const now = Math.floor(Date.now() / 1000);
    return json({ ...data, pending_commands: pendingCommands(queue, data, now), agent_seen: seen });
  });
}
