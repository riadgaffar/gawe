import assert from "node:assert/strict";
import { test } from "node:test";
import type { DecisionView } from "../lib/api-types.ts";
import { CLOSURE_FALLBACK, SYSTEM_ACTOR, decisionLine } from "../lib/decision-view.ts";

const AT = "2026-12-04T14:02:00Z";
const person = (over: Partial<DecisionView> = {}): DecisionView => ({
  outcome: "rejected", decided_by: "bob", decided_at: AT, comment: null, closed_because: null, ...over,
});
const closed = (code: string | null): DecisionView =>
  person({ decided_by: SYSTEM_ACTOR, closed_because: code });

test("nothing decided says nothing", () => {
  assert.equal(decisionLine(null), null);
  assert.equal(decisionLine(undefined), null);
});

test("a person's decision names them, with their reason as their own words", () => {
  assert.deepEqual(decisionLine(person({ comment: "Ask procurement first." })), {
    text: "Rejected by bob", at: AT, bySystem: false, reason: "Ask procurement first.", reasonBy: "bob",
  });
  const approved = decisionLine(person({ outcome: "approved" }));
  assert.equal(approved?.text, "Approved by bob");
  assert.equal(approved?.reason, null);
  assert.equal(decisionLine(person({ comment: "" }))?.reason, null);
});

test("each way a run ends reads as a closure by GAWE, never as a rejection", () => {
  const expected: Record<string, string> = {
    run_cancelled: "Closed by GAWE: the run was cancelled.",
    run_failed: "Closed by GAWE: the run failed.",
    run_denied: "Closed by GAWE: the run was denied by policy.",
    run_unknown: "Closed by GAWE: the run ended with an unknown result.",
    run_completed: "Closed by GAWE: the run ended.",
  };
  for (const [code, text] of Object.entries(expected)) {
    const line = decisionLine(closed(code));
    assert.equal(line?.text, text);
    assert.equal(line?.bySystem, true);
    assert.equal(line?.reason, null);
  }
});

test("an unknown or missing closure code gets the neutral fallback", () => {
  assert.equal(decisionLine(closed("run_exploded"))?.text, CLOSURE_FALLBACK);
  assert.equal(decisionLine(closed(null))?.text, CLOSURE_FALLBACK);
  // Even a comment on a system closure is never shown as someone's reason.
  const odd = decisionLine({ ...closed("run_cancelled"), comment: "run_cancelled" });
  assert.equal(odd?.reason, null);
  assert.doesNotMatch(odd?.text ?? "", /Rejected by/);
});

test("M36: a decision line uses the page's names, and the reason is credited to the short one", () => {
  const names = { line: (id: string) => `Bob Example · ${id}@example.test`, short: () => "Bob Example" };
  const line = decisionLine(person({ comment: "Ask procurement first." }), names);
  assert.equal(line?.text, "Rejected by Bob Example · bob@example.test");
  assert.equal(line?.reasonBy, "Bob Example");
  assert.equal(decisionLine(closed("run_cancelled"), names)?.text, "Closed by GAWE: the run was cancelled.");
});
