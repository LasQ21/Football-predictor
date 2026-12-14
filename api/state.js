// GET /api/state: the bot's last state.json, for the owner only (Telegram initData).
// Adds `pending_commands` (queued, not yet reported done by the Mac) and `agent_seen`
// (unix seconds of the Mac's last poll, or null: the cloud bot does not poll). Wakes the cloud
// bot when there is no data yet, commands are waiting or the data is older than STALE_S.
import { pendingCommands } from "./_commands.js";
import { STALE_S, STATE, agentSeen, guard, json, kickBot, readJson, readQueue, userFrom } from "./_lib.js";

export function GET(request) {
  return guard(async () => {
    userFrom(request);
    const [data, queue, seen] = await Promise.all([readJson(STATE), readQueue(), agentSeen()]);
    if (!data) {
      kickBot(request);
      return json({ error: "Даних ще немає: бот готує перше оновлення. Відкрийте застосунок за хвилину." }, 404);
    }
    const now = Math.floor(Date.now() / 1000);
    const pending = pendingCommands(queue, data, now);
    const generated = Date.parse(data.generated_at || "") / 1000;
    if (pending.length || !(now - generated < STALE_S)) kickBot(request);
    return json({ ...data, pending_commands: pending, agent_seen: seen });
  });
}
