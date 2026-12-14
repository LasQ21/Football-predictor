// POST /api/agent/push: the Mac uploads state.json (signed with its Ed25519 key).
import { STATE, agentBody, guard, json, markAgentSeen, writeJson } from "../_lib.js";
import { CommandError } from "../_commands.js";

export function POST(request) {
  return guard(async () => {
    const body = await agentBody(request);
    let data;
    try { data = JSON.parse(body); } catch { throw new CommandError("bad json"); }
    if (!data || typeof data !== "object" || data.schema_version !== 1) throw new CommandError("not a state.json");
    await writeJson(STATE, body);
    await markAgentSeen();
    return json({ ok: true });
  });
}
