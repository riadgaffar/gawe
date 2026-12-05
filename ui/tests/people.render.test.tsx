// M36: people shown by name. The components and pages are real; the API is a stand-in.
import { render, screen, within } from "@testing-library/react";
import { beforeEach, expect, test, vi } from "vitest";
import { ApprovalCard } from "../app/approvals/ApprovalCard";
import AuditPage from "../app/runs/[id]/audit/page";
import SettingsPage from "../app/settings/page";
import { Person } from "../components/Person";
import { Shell } from "../components/Shell";
import { StepDecision } from "../components/StepDecision";
import type { DecisionView, PersonView } from "../lib/api-types";
import { requireSession } from "../lib/session";
import { approval } from "./render-fixtures";
import { settingsView } from "./settings-fixtures";

vi.mock("@/app/actions", () => ({ decide: vi.fn(), logout: vi.fn(), verifyAudit: vi.fn(), proposeSettings: vi.fn() }));
vi.mock("../app/actions", () => ({ decide: vi.fn(), logout: vi.fn(), verifyAudit: vi.fn(), proposeSettings: vi.fn() }));
vi.mock("@/lib/session", () => ({ requireSession: vi.fn() }));
vi.mock("../lib/session", () => ({ requireSession: vi.fn() }));

const AT = "2026-12-04T14:02:00Z";
const person = (user_id: string, over: Partial<PersonView> = {}): PersonView => ({
  user_id, kind: "person", name: null, email: null, ...over,
});
const PEOPLE = new Map<string, PersonView>([
  ["u-bob", person("u-bob", { name: "Bob Example", email: "bob@example.test" })],
  ["u-ben", person("u-ben", { name: "Ben Example" })],
  ["u-cy", person("u-cy", { email: "cy@example.test" })],
  ["u-bot", person("u-bot", { kind: "service", name: "Nightly bot" })],
  ["u-tag", person("u-tag", { name: "<b>Bold</b> Name", email: "tag@example.test" })],
]);
const decision = (decided_by: string, over: Partial<DecisionView> = {}): DecisionView => ({
  outcome: "rejected", decided_by, decided_at: AT, comment: null, closed_because: null, ...over,
});

beforeEach(() => vi.mocked(requireSession).mockReset());

test("a decision names the person with their email, and credits the reason to their name", () => {
  render(<StepDecision decision={decision("u-bob", { comment: "Ask procurement." })} people={PEOPLE} />);
  expect(screen.getByTestId("step-decision")).toHaveTextContent("Rejected by Bob Example · bob@example.test");
  expect(screen.getByText("Bob Example's reason:")).toBeVisible();
});

test("without an email, the user id stands beside the name", () => {
  render(<StepDecision decision={decision("u-ben", { outcome: "approved" })} people={PEOPLE} />);
  expect(screen.getByTestId("step-decision")).toHaveTextContent("Approved by Ben Example · u-ben");
});

test("without a name, the email; a script is marked; an unknown id is itself", () => {
  const { rerender } = render(<StepDecision decision={decision("u-cy")} people={PEOPLE} />);
  expect(screen.getByTestId("step-decision")).toHaveTextContent("Rejected by cy@example.test");
  rerender(<StepDecision decision={decision("u-bot")} people={PEOPLE} />);
  expect(screen.getByTestId("step-decision")).toHaveTextContent("Rejected by Nightly bot (script)");
  rerender(<StepDecision decision={decision("u-nobody")} people={PEOPLE} />);
  expect(screen.getByTestId("step-decision")).toHaveTextContent("Rejected by u-nobody");
  rerender(<StepDecision decision={decision("u-bob")} />);  // no lookup at all
  expect(screen.getByTestId("step-decision")).toHaveTextContent("Rejected by u-bob");
});

test("a name with markup is shown as text", () => {
  render(<StepDecision decision={decision("u-tag")} people={PEOPLE} />);
  const line = screen.getByTestId("step-decision");
  expect(line).toHaveTextContent("Rejected by <b>Bold</b> Name · tag@example.test");
  expect(line.querySelector("b")).toBeNull();
});

test("where attribution is the point, the user id is visible, not only on hover", () => {
  render(<Person id="u-bob" people={PEOPLE} place="table" showId />);
  expect(screen.getByText("Bob Example")).toHaveAttribute("title", "bob@example.test · u-bob");
  expect(screen.getByText("u-bob")).toBeVisible();
});

test("the audit page labels actors, shows each id, and says what the names mean", async () => {
  const people = vi.fn(async (ids: string[]) => [...PEOPLE.values()].filter((p) => ids.includes(p.user_id)));
  vi.mocked(requireSession).mockResolvedValue({
    client: {
      audit: async () => [
        { seq: 1, type: "run.started", actor: "u-bob", payload_hash: "a".repeat(64), hash: "b".repeat(64), ts: AT },
        { seq: 2, type: "approval.closed", actor: "gawe.system", payload_hash: "c".repeat(64), hash: "d".repeat(64), ts: AT },
        { seq: 3, type: "step.executed", actor: "gawe.executor", payload_hash: "e".repeat(64), hash: "f".repeat(64), ts: AT },
      ],
      getRun: async () => ({ run_id: "run/1", model_mode: null }),
      people,
    } as never,
    me: { user_id: "u-ann", tenant_id: "t1", roles: ["case_manager"] },
  });
  render(await AuditPage({ params: Promise.resolve({ id: "run/1" }) }));
  expect(people).toHaveBeenCalledWith(["u-bob"]);  // GAWE's own actors are never looked up
  const rows = screen.getAllByRole("row");
  const row = (n: number) => {
    const found = rows[n];
    if (!found) throw new Error(`no row ${n}`);
    return within(found);
  };
  expect(row(1).getByText("Bob Example")).toBeVisible();
  expect(row(1).getByText("u-bob")).toBeVisible();
  expect(row(2).getByText("GAWE")).toBeVisible();
  expect(row(2).getByText("gawe.system")).toBeVisible();
  expect(row(3).getByText("gawe.executor")).toBeVisible();
  expect(screen.getByText("Names and emails are current; the user id is what the audit trail records.")).toBeVisible();
});

test("the settings page names who proposed a version, and falls back to the id when the lookup fails", async () => {
  const signedIn = (people: unknown) =>
    vi.mocked(requireSession).mockResolvedValue({
      client: { settings: async () => settingsView(), people } as never,
      me: { user_id: "dana", tenant_id: "t1", roles: ["security_admin"] },
    });
  signedIn(async () => [person("dana", { name: "Dana Admin", email: "dana@example.test" })]);
  const { unmount } = render(await SettingsPage());
  expect(screen.getByText(/proposed by Dana Admin · dana@example\.test/)).toBeVisible();
  unmount();
  signedIn(async () => { throw new Error("API down"); });
  render(await SettingsPage());
  expect(screen.getByText(/proposed by dana\b/)).toBeVisible();
});

test("the approval card shows the requester the page labelled", () => {
  render(<ApprovalCard approval={approval()} requestedBy="Alice Example · alice@example.test" />);
  expect(screen.getByText(/Requested by Alice Example · alice@example\.test/)).toBeVisible();
});

test("the header shows the signed-in person's name, with their email and id on hover", () => {
  const { rerender } = render(
    <Shell me={{ user_id: "u-ann", tenant_id: "t1", roles: ["case_manager"], name: "Ann Example", email: "ann@example.test" }}>x</Shell>,
  );
  expect(screen.getByText("Ann Example")).toHaveAttribute("title", "ann@example.test · u-ann");
  rerender(<Shell me={{ user_id: "u-ann", tenant_id: "t1", roles: ["case_manager"] }}>x</Shell>);
  expect(screen.getByText("u-ann")).toBeVisible();
});
