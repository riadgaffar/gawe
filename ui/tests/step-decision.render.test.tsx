// M34: the decision under a step's status on the run page. The component is real.
import { render, screen } from "@testing-library/react";
import { expect, test } from "vitest";
import type { DecisionView } from "@/lib/api-types";
import { StepDecision } from "@/components/StepDecision";

const AT = "2026-12-04T14:02:00Z";
const decision = (over: Partial<DecisionView> = {}): DecisionView => ({
  outcome: "rejected", decided_by: "bob", decided_at: AT, comment: null, closed_because: null, ...over,
});

test("a rejection with a reason shows who, when and the reason as theirs", () => {
  render(<StepDecision decision={decision({ comment: "Not with this vendor.\nAsk procurement first." })} />);
  const line = screen.getByTestId("step-decision");
  expect(line).toHaveTextContent("Rejected by bob");
  expect(screen.getByText("bob's reason:")).toBeVisible();
  const reason = screen.getByRole("blockquote");
  expect(reason.textContent).toBe("Not with this vendor.\nAsk procurement first.");
  expect(reason).toHaveStyle({ whiteSpace: "pre-wrap" });
  expect(line.querySelector("time")).toHaveAttribute("dateTime", AT);
});

test("an approval without a reason shows who and when only", () => {
  render(<StepDecision decision={decision({ outcome: "approved" })} />);
  expect(screen.getByTestId("step-decision")).toHaveTextContent("Approved by bob");
  expect(screen.queryByRole("blockquote")).not.toBeInTheDocument();
  expect(screen.queryByText(/reason:/)).not.toBeInTheDocument();
});

test("a closure by GAWE is never shown as a rejection or a reason", () => {
  render(<StepDecision decision={decision({ decided_by: "gawe.system", closed_because: "run_cancelled" })} />);
  const line = screen.getByTestId("step-decision");
  expect(line).toHaveTextContent("Closed by GAWE: the run was cancelled.");
  expect(line).not.toHaveTextContent("Rejected by");
  expect(screen.queryByRole("blockquote")).not.toBeInTheDocument();
});

test("a reason with markup is shown as text, not rendered", () => {
  render(<StepDecision decision={decision({ comment: '<b>bold</b><img src=x onerror="alert(1)">' })} />);
  expect(screen.getByRole("blockquote").textContent).toBe('<b>bold</b><img src=x onerror="alert(1)">');
  expect(document.querySelector("b")).toBeNull();
  expect(document.querySelector("img")).toBeNull();
});

test("nothing decided shows nothing", () => {
  const { container } = render(<StepDecision decision={null} />);
  expect(container).toBeEmptyDOMElement();
});
