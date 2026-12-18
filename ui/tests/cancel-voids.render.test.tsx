// M39: voided approvals and a cancel on the run page. The components are real.
import { render, screen } from "@testing-library/react";
import { expect, test } from "vitest";
import type { StepView } from "@/lib/api-types";
import { CancelSummary } from "@/components/CancelSummary";
import { StepVoids } from "@/components/StepVoids";

const AT = "2026-12-17T10:00:00Z";
const step = (over: Partial<StepView> = {}): StepView => ({
  step_id: "write", tool: "email.send", status: "awaiting_approval", depends_on: [],
  policy_outcome: "needs_approval", policy_rule_ids: [], policy_checks: [], approver_role: "legal_reviewer",
  action_hash: "a".repeat(64), error: null, ...over,
});

test("a voided approval shows why, and the step shows it is asking again", () => {
  render(<StepVoids step={step({
    voided_approvals: [{ decided_by: "bob", decided_at: AT, voided_at: AT, reason: "approver_lost" }],
    asking_again: true,
  })} />);
  const voids = screen.getByTestId("step-voids");
  expect(voids).toHaveTextContent("Approval by bob no longer counts: they lost the authority");
  expect(voids).toHaveTextContent("Asking again: this step needs a fresh approval");
  expect(voids.querySelector("time")).toHaveAttribute("dateTime", AT);
});

test("once the fresh approval is in, the voided one stays in the history without asking again", () => {
  render(<StepVoids step={step({
    status: "succeeded",
    voided_approvals: [{ decided_by: "bob", decided_at: AT, voided_at: AT, reason: "approver_lost" }],
    asking_again: false,
  })} />);
  expect(screen.getByTestId("step-voids")).not.toHaveTextContent("Asking again");
});

test("a step with nothing voided shows nothing", () => {
  const { container } = render(<StepVoids step={step()} />);
  expect(container).toBeEmptyDOMElement();
});

test("a cancel shows its outcome and each step's state", () => {
  render(<CancelSummary cancel={{
    outcome: "cancelled",
    steps: [{ step_id: "get", state: "completed_read" }, { step_id: "write", state: "uncertain" }],
  }} />);
  const summary = screen.getByTestId("cancel-summary");
  expect(summary).toHaveTextContent("The run was cancelled.");
  expect(summary.querySelector('[data-state="completed_read"]')).toHaveTextContent("Read completed");
  expect(summary.querySelector('[data-state="uncertain"]')).toHaveTextContent("May have reached the target; not confirmed");
});

test("no cancel shows nothing", () => {
  const { container } = render(<CancelSummary cancel={null} />);
  expect(container).toBeEmptyDOMElement();
});
