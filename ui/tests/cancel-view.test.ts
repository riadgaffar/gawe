import assert from "node:assert/strict";
import { test } from "node:test";
import type { CancelStepState } from "../lib/api-types.ts";
import { ASKING_AGAIN, CANCEL_STATES, cancelModel, voidLines } from "../lib/cancel-view.ts";

const AT = "2026-12-17T10:00:00Z";
const LATER = "2026-12-17T10:05:00Z";

test("no voided approvals says nothing", () => {
  assert.deepEqual(voidLines({}), []);
  assert.deepEqual(voidLines({ voided_approvals: [] }), []);
});

test("an approver who lost the role is named, with why their approval no longer counts", () => {
  const lines = voidLines(
    { voided_approvals: [{ decided_by: "bob", decided_at: AT, voided_at: LATER, reason: "approver_lost" }] },
    (id) => (id === "bob" ? "Bob Reyes" : id),
  );
  assert.deepEqual(lines, [{
    text: "Approval by Bob Reyes no longer counts: they lost the authority it relied on before the step was sent.",
    decidedAt: AT,
    voidedAt: LATER,
  }]);
});

test("a tie between two requests is explained as a tie, not as anyone's fault", () => {
  const [line] = voidLines({
    voided_approvals: [{ decided_by: "bob", decided_at: AT, voided_at: LATER, reason: "ambiguous_order" }],
  });
  assert.ok(line);
  assert.match(line.text, /two approval requests were made at the same moment/);
  assert.doesNotMatch(line.text, /lost/);
});

test("asking again says a fresh approval is needed", () => {
  assert.match(ASKING_AGAIN, /fresh approval/);
});

test("every cancel state has its own plain label", () => {
  const states: CancelStepState[] = [
    "confirmed", "disputed", "uncertain", "running", "completed_read", "failed_read", "not_sent", "stopped",
  ];
  assert.deepEqual(Object.keys(CANCEL_STATES).sort(), [...states].sort());
  assert.equal(new Set(Object.values(CANCEL_STATES)).size, states.length);
});

test("a cancel's model keeps each step's state and says what the outcome means", () => {
  assert.equal(cancelModel(null), null);
  assert.equal(cancelModel(undefined), null);
  const pending = cancelModel({
    outcome: "pending",
    steps: [{ step_id: "get", state: "running" }, { step_id: "write", state: "stopped" }],
  });
  assert.ok(pending);
  assert.match(pending.summary, /still finishing/);
  assert.deepEqual(pending.steps, [
    { stepId: "get", label: "Still running", state: "running" },
    { stepId: "write", label: "Stopped before it started", state: "stopped" },
  ]);
  assert.match(cancelModel({ outcome: "cancelled", steps: [] })!.summary, /was cancelled/);
  assert.match(cancelModel({ outcome: "already_finished", steps: [] })!.summary, /already finished/);
});
