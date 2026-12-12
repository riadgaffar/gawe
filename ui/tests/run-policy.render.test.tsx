// The run page's Policy column after an approval: a past decision, not a second open approval.
import { render, screen, within } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import { requireSession } from "../lib/session";
import { RUN } from "./document-fixtures";

vi.mock("@/app/actions", () => ({ startRun: vi.fn(), logout: vi.fn(), cancelRun: vi.fn(), resumeRun: vi.fn(), requestUndo: vi.fn() }));
vi.mock("@/lib/session", () => ({ requireSession: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn() }), notFound: vi.fn() }));

const step = (step_id: string, status: string) => ({
  step_id, tool: "esign.send", status, depends_on: [], policy_outcome: "needs_approval",
  policy_rule_ids: ["signature-high-value-needs-finance"], policy_checks: [], approver_role: "finance_approver",
  action_hash: "a".repeat(64), error: null,
});

test("an approved step's policy reads as done; a waiting one still waits", async () => {
  // The page follows a run in progress over server-sent events; jsdom has none.
  vi.stubGlobal("EventSource", class { close() {} addEventListener() {} onmessage = null; onerror = null; });
  const run = { ...RUN, status: "paused_for_approval", steps: [step("s1", "succeeded"), step("s2", "awaiting_approval")] };
  vi.mocked(requireSession).mockResolvedValue({ client: { getRun: vi.fn().mockResolvedValue(run), people: vi.fn().mockResolvedValue([]) }, me: { user_id: "fiona", roles: [] } } as never);
  const { default: RunPage } = await import("../app/runs/[id]/page");
  render(await RunPage({ params: Promise.resolve({ id: "r1" }) }));
  expect(screen.getByRole("columnheader", { name: "Role" })).toBeInTheDocument();
  const rows = screen.getAllByRole("row");
  const done = rows[1]!;
  const waiting = rows[2]!;
  expect(within(done).getByText("needed approval")).toHaveClass("tone-neutral");
  expect(within(done).queryByText("needs approval")).toBeNull();
  expect(within(waiting).getByText("needs approval")).toHaveClass("tone-wait");
  expect(within(done).getByText("signature-high-value-needs-finance")).toBeVisible();
  expect(within(done).getByText("finance_approver")).toBeVisible();
  vi.unstubAllGlobals();
});
