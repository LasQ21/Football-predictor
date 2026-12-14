// GET /api/agent/command: the live command queue for the Mac (signed with its Ed25519 key).
import { liveCommands } from "../_commands.js";
import { agentBody, guard, json, markAgentSeen, readQueue } from "../_lib.js";

export function GET(request) {
  return guard(async () => {
    await agentBody(request);
    await markAgentSeen();
    const queue = await readQueue();
    return json({ commands: liveCommands(queue, Math.floor(Date.now() / 1000)) });
  });
}
