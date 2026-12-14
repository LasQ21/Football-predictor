// node --test tests/js   (command validation and queue: webapp/api/_commands.js)
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  COMMAND_TTL_S, CommandError, MAX_QUEUE, enqueue, liveCommands, pendingCommands, validateCommand,
} from "../../webapp/api/_commands.js";

const MID = "E0-2627-20261219-Nott'm Forest-Man United";

test("refresh needs nothing else", () => {
  assert.deepEqual(validateCommand({ cmd: "refresh", junk: 1 }), { cmd: "refresh" });
});

test("a placed mark keeps outcome, odds and stake; unknown keys are dropped", () => {
  assert.deepEqual(
    validateCommand({ cmd: "mark", match_id: MID, action: "placed", outcome: "a", odds: 2.35, stake: 50, by: 1 }),
    { cmd: "mark", match_id: MID, action: "placed", outcome: "a", odds: 2.35, stake: 50 },
  );
  assert.deepEqual(validateCommand({ cmd: "mark", match_id: MID, action: "placed" }),
    { cmd: "mark", match_id: MID, action: "placed" });
});

test("skipped and undo carry no money", () => {
  for (const action of ["skipped", "undo"]) {
    assert.deepEqual(validateCommand({ cmd: "mark", match_id: MID, action, odds: 3, stake: 10 }),
      { cmd: "mark", match_id: MID, action });
  }
});

for (const [name, body] of [
  ["null", null],
  ["array", [1]],
  ["unknown cmd", { cmd: "kill" }],
  ["missing match_id", { cmd: "mark", action: "placed" }],
  ["bad match_id", { cmd: "mark", match_id: "../../etc/passwd", action: "placed" }],
  ["control chars", { cmd: "mark", match_id: "E0-2627-20261219-A\nB-C", action: "placed" }],
  ["bad action", { cmd: "mark", match_id: MID, action: "won" }],
  ["bad outcome", { cmd: "mark", match_id: MID, action: "placed", outcome: "x" }],
  ["odds below 1.01", { cmd: "mark", match_id: MID, action: "placed", odds: 1 }],
  ["odds as text", { cmd: "mark", match_id: MID, action: "placed", odds: "2.5" }],
  ["NaN stake", { cmd: "mark", match_id: MID, action: "placed", stake: NaN }],
  ["negative stake", { cmd: "mark", match_id: MID, action: "placed", stake: -5 }],
  ["huge stake", { cmd: "mark", match_id: MID, action: "placed", stake: 1e9 }],
]) {
  test(`rejects ${name}`, () => {
    assert.throws(() => validateCommand(body), (e) => e instanceof CommandError && e.status === 400);
  });
}

test("the queue drops expired commands and refuses to grow without bound", () => {
  const now = 1_800_000_000;
  const old = { id: "r-old", cmd: "refresh", ts: now - COMMAND_TTL_S.refresh - 1 };
  const mark = { id: "m", cmd: "mark", ts: now - 3600 };
  const q = enqueue({ commands: [old, mark] }, { id: "new", cmd: "refresh", ts: now }, now);
  assert.deepEqual(q.commands.map((c) => c.id), ["m", "new"]);
  assert.deepEqual(liveCommands({ commands: [mark] }, now + COMMAND_TTL_S.mark), []);
  const full = { commands: Array.from({ length: MAX_QUEUE }, (_, i) => ({ id: `c${i}`, cmd: "mark", ts: now })) };
  assert.throws(() => enqueue(full, { id: "x", cmd: "refresh", ts: now }, now), (e) => e.status === 429);
  assert.deepEqual(enqueue(null, { id: "a", cmd: "refresh", ts: now }, now).commands.length, 1);
});

test("pending = live commands the Mac has not reported", () => {
  const now = 1_800_000_000;
  const queue = { commands: [{ id: "a", cmd: "mark", ts: now }, { id: "b", cmd: "mark", ts: now }] };
  const state = { commands_done: [{ id: "a", status: "done" }] };
  assert.deepEqual(pendingCommands(queue, state, now).map((c) => c.id), ["b"]);
  assert.deepEqual(pendingCommands(queue, {}, now).length, 2);
});
