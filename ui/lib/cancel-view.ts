// M39: what the run page says about voided approvals and a cancel (plain helpers for the Node
// test runner).
import type { CancelStepState, CancelView, StepView, VoidedApprovalView } from "./api-types.ts";

const VOID_REASONS: Record<VoidedApprovalView["reason"], string> = {
  approver_lost: "they lost the authority it relied on before the step was sent",
  ambiguous_order: "two approval requests were made at the same moment, so neither counts",
};

export type VoidLine = { text: string; decidedAt: string; voidedAt: string };

/** Each voided approval, oldest first: who approved, and why it no longer counts. */
export function voidLines(
  step: Pick<StepView, "voided_approvals">,
  name: (id: string) => string = (id) => id,
): VoidLine[] {
  return (step.voided_approvals ?? []).map((v) => ({
    text:
      v.reason === "approver_lost"
        ? `Approval by ${name(v.decided_by)} no longer counts: ${VOID_REASONS.approver_lost}.`
        : `Approval by ${name(v.decided_by)} no longer counts: ${VOID_REASONS.ambiguous_order}.`,
    decidedAt: v.decided_at,
    voidedAt: v.voided_at,
  }));
}

export const ASKING_AGAIN = "Asking again: this step needs a fresh approval before it is sent.";

export const CANCEL_STATES: Record<CancelStepState, string> = {
  confirmed: "Sent and confirmed by the target",
  disputed: "Sent; the target's record disagrees",
  uncertain: "May have reached the target; not confirmed",
  running: "Still running",
  completed_read: "Read completed",
  failed_read: "Read failed",
  not_sent: "Not sent",
  stopped: "Stopped before it started",
};

const OUTCOMES: Record<CancelView["outcome"], string> = {
  cancelled: "The run was cancelled. Nothing new starts; each step's outcome is below.",
  pending:
    "Cancel requested. Nothing new starts. GAWE is still finishing the run: a step still running, or the run's own records.",
  already_finished: "The run had already finished when the cancel arrived.",
};

export type CancelModel = { summary: string; steps: { stepId: string; label: string; state: CancelStepState }[] };

export function cancelModel(cancel: CancelView | null | undefined): CancelModel | null {
  if (!cancel) return null;
  return {
    summary: OUTCOMES[cancel.outcome],
    steps: cancel.steps.map((s) => ({ stepId: s.step_id, label: CANCEL_STATES[s.state], state: s.state })),
  };
}
