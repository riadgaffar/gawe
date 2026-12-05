// M34: what the run page says about a step's decision (plain helpers for the Node test runner).
import type { DecisionView } from "./api-types.ts";

export const SYSTEM_ACTOR = "gawe.system";

const CLOSURES: Record<string, string> = {
  run_cancelled: "Closed by GAWE: the run was cancelled.",
  run_failed: "Closed by GAWE: the run failed.",
  run_denied: "Closed by GAWE: the run was denied by policy.",
  run_unknown: "Closed by GAWE: the run ended with an unknown result.",
  run_completed: "Closed by GAWE: the run ended.",
};
export const CLOSURE_FALLBACK = "Closed by GAWE because the run ended.";

export type DecisionLine = {
  text: string;
  at: string;
  bySystem: boolean;
  // A person's own words, shown as theirs; never set for a closure by GAWE.
  reason: string | null;
  reasonBy: string | null;
};

// M36: how to show the person who decided: a full line label and a short one, from
// lib/person-label.ts. Without them, the user id.
export type Names = { line: (id: string) => string; short: (id: string) => string };
const IDS: Names = { line: (id) => id, short: (id) => id };

export function decisionLine(
  decision: DecisionView | null | undefined,
  names: Names = IDS,
): DecisionLine | null {
  if (!decision) return null;
  if (decision.decided_by === SYSTEM_ACTOR) {
    // Never "Rejected by": GAWE closed it; nobody decided against it.
    const text = (decision.closed_because && CLOSURES[decision.closed_because]) || CLOSURE_FALLBACK;
    return { text, at: decision.decided_at, bySystem: true, reason: null, reasonBy: null };
  }
  const verb = decision.outcome === "approved" ? "Approved" : "Rejected";
  return {
    text: `${verb} by ${names.line(decision.decided_by)}`,
    at: decision.decided_at,
    bySystem: false,
    reason: decision.comment ? decision.comment : null,
    reasonBy: decision.comment ? names.short(decision.decided_by) : null,
  };
}
