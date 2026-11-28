import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test, vi } from "vitest";
import { ApprovalCard } from "../app/approvals/ApprovalCard";
import { proposeSettings } from "../app/actions";
import SettingsPage from "../app/settings/page";
import { Shell } from "../components/Shell";
import { requireSession } from "../lib/session";
import { approval } from "./render-fixtures";
import { ACTIVE, dryRun, settingsView } from "./settings-fixtures";

// Only the server actions and the session are replaced; pages, forms and components are real.
vi.mock("@/app/actions", () => ({ decide: vi.fn(), logout: vi.fn(), proposeSettings: vi.fn() }));
vi.mock("../app/actions", () => ({ decide: vi.fn(), logout: vi.fn(), proposeSettings: vi.fn() }));
vi.mock("@/lib/session", () => ({ requireSession: vi.fn() }));
vi.mock("../lib/session", () => ({ requireSession: vi.fn() }));

function signedIn(roles: string[]) {
  const settings = vi.fn(async () => settingsView());
  vi.mocked(requireSession).mockResolvedValue({
    client: { settings } as never,
    me: { user_id: "dana", tenant_id: "t1", roles },
  });
  return settings;
}

beforeEach(() => {
  vi.mocked(requireSession).mockReset();
  vi.mocked(proposeSettings).mockReset();
});

test("an admin sees the active values, the form from the schema and every version", async () => {
  signedIn(["admin"]);
  render(await SettingsPage());
  const active = screen.getByRole("region", { name: "Active settings" });
  expect(within(active).getByRole("row", { name: /large deal threshold 100,000/ })).toBeVisible();
  expect(within(active).getByRole("row", { name: /blocked domains competitor\.example, evil\.example/ })).toBeVisible();
  const form = screen.getByRole("form", { name: "Propose new settings" });
  expect(within(form).getByRole("checkbox", { name: "low" })).toBeChecked();
  expect(within(form).getByRole("checkbox", { name: "medium" })).not.toBeChecked();
  expect(within(form).getByRole("spinbutton", { name: /large deal threshold/ })).toHaveValue(100000);
  expect(within(form).getByRole("textbox", { name: /blocked domains/ })).toHaveValue("competitor.example\nevil.example");
  const versions = screen.getByRole("region", { name: "Versions" });
  expect(within(versions).getByText(/replacing version 1, proposed by dana/)).toBeVisible();
  expect(within(versions).getByRole("link", { name: "run" })).toHaveAttribute("href", "/runs/settings%2Frun");
  expect(screen.getByRole("link", { name: "Settings" })).toHaveAttribute("href", "/settings");
});

test("a security approver reads the settings but gets no form", async () => {
  signedIn(["security_admin"]);
  render(await SettingsPage());
  expect(screen.getByRole("region", { name: "Active settings" })).toBeVisible();
  expect(screen.queryByRole("form", { name: "Propose new settings" })).not.toBeInTheDocument();
});

test("anyone else is told who the page is for, and asks the API for nothing", async () => {
  const settings = signedIn(["case_manager"]);
  render(await SettingsPage());
  expect(screen.getByText(/for admins and security approvers/)).toBeVisible();
  expect(settings).not.toHaveBeenCalled();
  expect(screen.queryByRole("link", { name: "Settings" })).not.toBeInTheDocument();
});

test("the form sends every setting and shows the API's problems", async () => {
  signedIn(["admin"]);
  vi.mocked(proposeSettings).mockResolvedValue({
    error: "Some settings need fixing.",
    problems: ["large deal threshold is below the smallest value allowed."],
  });
  const user = userEvent.setup();
  render(await SettingsPage());
  const form = screen.getByRole("form", { name: "Propose new settings" });
  await user.click(within(form).getByRole("checkbox", { name: "low" }));
  await user.click(within(form).getByRole("checkbox", { name: "medium" }));
  await user.click(within(form).getByRole("button", { name: "Propose" }));
  const sent = vi.mocked(proposeSettings).mock.calls[0]?.[1] as FormData;
  expect(sent.getAll("review_levels_always")).toEqual(["medium"]);
  expect(sent.get("large_deal_threshold")).toBe("100000");
  expect(await screen.findByRole("alert")).toHaveTextContent("Some settings need fixing.");
  expect(screen.getByRole("list", { name: "Problems" })).toHaveTextContent("below the smallest value");
});

test("a settings approval shows was and now and the dry run before the decision", () => {
  const change = {
    app: "contract_review",
    version: 2,
    base_version: 1,
    was: ACTIVE,
    now: { ...ACTIVE, review_levels_always: [] },
    dry_run: dryRun(),
  };
  render(
    <ApprovalCard
      approval={approval({
        tool: "gawe.settings.apply",
        approver_role: "security_admin",
        reason: "A change to the company's settings needs a security approver",
        preparation: { settings_change: change },
      })}
    />,
  );
  const section = screen.getByRole("region", { name: "Settings change" });
  expect(within(section).getByText(/Version 2 of the contract review settings, replacing version 1/)).toBeVisible();
  const changed = within(section).getByRole("row", { name: /review levels always \(changed\)/ });
  expect(within(changed).getAllByRole("cell").map((c) => c.textContent)).toEqual(["low", "(none)"]);
  expect(within(section).getByRole("row", { name: /^large deal threshold 100,000 100,000$/ })).toBeVisible();
  const dry = within(section).getByLabelText("Dry run");
  expect(dry).toHaveTextContent("1 of 3 recorded decisions from the last 7 days would change.");
  expect(within(dry).getByRole("list", { name: "Decisions that would change" })).toHaveTextContent(
    "crm.write_assessment, step rate: waits for approval → goes through",
  );
  expect(within(dry).getByRole("list", { name: "Runs that keep their version" })).toHaveTextContent("keeps version 1");
  expect(dry).toHaveTextContent("can't show a different plan");
  expect(screen.getByRole("button", { name: "Approve" })).toBeVisible();
});

test("an ordinary approval shows no settings section", () => {
  render(<ApprovalCard approval={approval()} />);
  expect(screen.queryByRole("region", { name: "Settings change" })).not.toBeInTheDocument();
});

test("the navigation links to settings only for those who may read them", () => {
  const { rerender } = render(<Shell me={{ user_id: "s", tenant_id: "t1", roles: ["security_admin"] }}>x</Shell>);
  expect(screen.getByRole("link", { name: "Settings" })).toBeVisible();
  rerender(<Shell me={{ user_id: "b", tenant_id: "t1", roles: ["legal_reviewer"] }}>x</Shell>);
  expect(screen.queryByRole("link", { name: "Settings" })).not.toBeInTheDocument();
});
