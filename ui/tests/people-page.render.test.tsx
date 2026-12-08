import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test, vi } from "vitest";
import { ApprovalCard } from "../app/approvals/ApprovalCard";
import { proposePeople } from "../app/actions";
import PeoplePage from "../app/people/page";
import { Shell } from "../components/Shell";
import { ApiError } from "../lib/api-client";
import type { MemberView, PeopleChangeView } from "../lib/api-types";
import { requireSession } from "../lib/session";
import { change, member, members, peopleChangePrep } from "./people-fixtures";
import { approval } from "./render-fixtures";

// Only the server actions and the session are replaced; pages, forms and components are real.
vi.mock("@/app/actions", () => ({ decide: vi.fn(), logout: vi.fn(), proposePeople: vi.fn() }));
vi.mock("../app/actions", () => ({ decide: vi.fn(), logout: vi.fn(), proposePeople: vi.fn() }));
vi.mock("@/lib/session", () => ({ requireSession: vi.fn() }));
vi.mock("../lib/session", () => ({ requireSession: vi.fn() }));

function signedIn(
  roles: string[],
  {
    list = members(),
    changes = [
      change(),
      change({ change_id: "c-2", kind: "invite", subject: null, email: "eve@acme.example", roles_added: ["auditor"], state: "refused", code: "unknown_role", run_id: null }),
      change({ change_id: "c-3", kind: "disable", subject: "u-di", roles_added: [], source: "operator", proposed_by: null, state: "applied", run_id: null }),
    ],
    fail,
  }: { list?: MemberView[]; changes?: PeopleChangeView[]; fail?: Error } = {},
) {
  const calls = {
    members: vi.fn(async () => {
      if (fail) throw fail;
      return list;
    }),
    peopleChanges: vi.fn(async () => {
      if (fail) throw fail;
      return changes;
    }),
  };
  vi.mocked(requireSession).mockResolvedValue({
    client: calls as never,
    me: { user_id: "u-ann", tenant_id: "t1", roles },
  });
  return calls;
}

beforeEach(() => {
  vi.mocked(requireSession).mockReset();
  vi.mocked(proposePeople).mockReset();
});

test("an admin sees every member, a change form for everyone else, the invite form and the history", async () => {
  signedIn(["admin"]);
  render(await PeoplePage());
  const table = screen.getByRole("region", { name: "Members" });
  const cy = within(table).getByRole("row", { name: /^Cy cy@acme\.example active legal_reviewer/ });
  expect(cy).toBeVisible();
  // A person without a name is shown by their email.
  expect(within(table).getByRole("row", { name: /^di@acme\.example di@acme\.example disabled \(none\)/ })).toBeVisible();
  // Nobody changes themselves: Ann's row has no form.
  const ann = within(table).getByRole("row", { name: /^Ann / });
  expect(within(ann).getByText("You: another admin changes you.")).toBeVisible();
  expect(within(ann).queryByRole("form")).not.toBeInTheDocument();
  expect(screen.getByRole("form", { name: "Change the roles of Cy · cy@acme.example" })).toBeInTheDocument();
  expect(screen.getByRole("form", { name: "Disable Cy · cy@acme.example" })).toBeInTheDocument();
  expect(screen.getByRole("form", { name: "Enable di@acme.example" })).toBeInTheDocument();
  expect(screen.getByRole("form", { name: "Invite someone" })).toBeVisible();
  const history = screen.getByRole("region", { name: "Changes" });
  const items = within(history).getAllByRole("listitem").map((li) => li.textContent);
  expect(items[0]).toMatch(/^Change roles: add case_manager for Cy · cy@acme\.example proposed, proposed by Ann · ann@acme\.example/);
  expect(items[1]).toMatch(/^Invite: add auditor \(Nothing in the loaded rules or tools uses one of those roles.*\) for eve@acme\.example refused/);
  expect(items[2]).toMatch(/^Disable for di@acme\.example applied, by an operator command/);
  expect(within(history).getByRole("link", { name: "run" })).toHaveAttribute("href", "/runs/people%2Frun");
  expect(screen.getByRole("link", { name: "People" })).toHaveAttribute("href", "/people");
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

test("the role suggestions are the engine's and the roles people hold", async () => {
  signedIn(["admin"]);
  const { container } = render(await PeoplePage());
  const options = [...container.querySelectorAll("datalist#people-roles option")].map((o) => o.getAttribute("value"));
  expect(options).toEqual(["admin", "case_manager", "legal_reviewer", "security_admin"]);
});

test("a security approver reads people and changes but gets no forms", async () => {
  signedIn(["security_admin"]);
  render(await PeoplePage());
  expect(screen.getByRole("region", { name: "Members" })).toBeVisible();
  expect(screen.getByRole("region", { name: "Changes" })).toBeVisible();
  expect(screen.queryByRole("form")).not.toBeInTheDocument();
  expect(screen.queryByRole("columnheader", { name: "Change" })).not.toBeInTheDocument();
});

test("anyone else is told who the page is for, and asks the API for nothing", async () => {
  const calls = signedIn(["case_manager"]);
  render(await PeoplePage());
  expect(screen.getByText(/for admins and security approvers/)).toBeVisible();
  expect(calls.members).not.toHaveBeenCalled();
  expect(calls.peopleChanges).not.toHaveBeenCalled();
  expect(screen.queryByRole("link", { name: "People" })).not.toBeInTheDocument();
});

test("in token mode the page says people need OIDC, and shows no forms", async () => {
  signedIn(["admin"], {
    fail: new ApiError(404, "people_need_oidc", "people are managed through the API only in OIDC mode"),
  });
  render(await PeoplePage());
  expect(screen.getByRole("status")).toHaveTextContent(/only when GAWE signs people in with OIDC.*tokens file/);
  expect(screen.queryByRole("region", { name: "Members" })).not.toBeInTheDocument();
  expect(screen.queryByRole("form")).not.toBeInTheDocument();
});

test("any other failure is not hidden behind the OIDC notice", async () => {
  signedIn(["admin"], { fail: new ApiError(500, "error", "boom") });
  await expect(PeoplePage()).rejects.toThrow("boom");
});

test("without a governing pair the page says so and offers no changes", async () => {
  signedIn(["admin"], { list: [member({ roles: ["admin", "security_admin"] }), member({ user_id: "u-cy", name: "Cy", roles: ["legal_reviewer"] })] });
  render(await PeoplePage());
  expect(screen.getByRole("alert")).toHaveTextContent(/no governing pair.*--allow-no-governing-pair/);
  expect(screen.queryByRole("form")).not.toBeInTheDocument();
  expect(screen.getByRole("region", { name: "Members" })).toBeVisible();
});

test("a role change sends the person, the roles to add and remove, and shows what it means", async () => {
  signedIn(["admin"]);
  vi.mocked(proposePeople).mockResolvedValue({
    ok: "Change roles: proposed. It applies once a security approver approves it.",
    lines: ["Roles before: legal_reviewer. After: case_manager."],
    link: "/runs/people%2Frun",
  });
  const user = userEvent.setup();
  render(await PeoplePage());
  const row = screen.getByRole("row", { name: /^Cy / });
  await user.click(within(row).getByText("Change"));
  const formEl = screen.getByRole("form", { name: "Change the roles of Cy · cy@acme.example" });
  await user.type(within(formEl).getByRole("combobox", { name: /Roles to add/ }), "case_manager");
  await user.click(within(formEl).getByRole("checkbox", { name: "legal_reviewer" }));
  await user.click(within(formEl).getByRole("button", { name: "Propose" }));
  const sent = vi.mocked(proposePeople).mock.calls[0]?.[1] as FormData;
  expect(sent.get("kind")).toBe("roles");
  expect(sent.get("user_id")).toBe("u-cy");
  expect(sent.get("add")).toBe("case_manager");
  expect(sent.getAll("remove")).toEqual(["legal_reviewer"]);
  expect(await within(formEl).findByRole("status")).toHaveTextContent("proposed");
  expect(within(formEl).getByRole("list", { name: "What the change means" })).toHaveTextContent("After: case_manager.");
  expect(within(formEl).getByRole("link", { name: "Open the approval run" })).toHaveAttribute("href", "/runs/people%2Frun");
});

test("disabling sends only the kind and the person", async () => {
  signedIn(["admin"]);
  vi.mocked(proposePeople).mockResolvedValue({ ok: "Disable: applied.", lines: [] });
  const user = userEvent.setup();
  render(await PeoplePage());
  const row = screen.getByRole("row", { name: /^Cy / });
  await user.click(within(row).getByText("Change"));
  const formEl = screen.getByRole("form", { name: "Disable Cy · cy@acme.example" });
  await user.click(within(formEl).getByRole("button", { name: "Disable now" }));
  const sent = vi.mocked(proposePeople).mock.calls[0]?.[1] as FormData;
  expect([...sent.keys()].sort()).toEqual(["kind", "user_id"]);
  expect(sent.get("kind")).toBe("disable");
  expect(await within(formEl).findByRole("status")).toHaveTextContent("Disable: applied.");
});

test("an invite shows the API's refusal in words", async () => {
  signedIn(["admin"]);
  vi.mocked(proposePeople).mockResolvedValue({ error: "An invite for that email is already waiting for approval." });
  const user = userEvent.setup();
  render(await PeoplePage());
  const formEl = screen.getByRole("form", { name: "Invite someone" });
  await user.type(within(formEl).getByRole("textbox", { name: "Email" }), "eve@acme.example");
  await user.type(within(formEl).getByRole("combobox", { name: /Roles/ }), "legal_reviewer");
  await user.click(within(formEl).getByRole("button", { name: "Propose the invite" }));
  const sent = vi.mocked(proposePeople).mock.calls[0]?.[1] as FormData;
  expect(sent.get("kind")).toBe("invite");
  expect(sent.get("email")).toBe("eve@acme.example");
  expect(await within(formEl).findByRole("alert")).toHaveTextContent("already waiting for approval");
});

test("a people approval shows the person, roles before and after, and the proposer with their email", () => {
  const people = new Map([["u-ann", { user_id: "u-ann", kind: "person" as const, name: "Ann", email: "ann@acme.example" }]]);
  render(
    <ApprovalCard
      approval={approval({
        tool: "gawe.people.apply",
        approver_role: "security_admin",
        reason: "A change to people needs a security approver",
        requested_by: "u-ann",
        preparation: { people_change: peopleChangePrep() },
      })}
      people={people}
    />,
  );
  const section = screen.getByRole("region", { name: "People change" });
  expect(within(section).getByText("Change the roles of Cy · cy@acme.example.")).toBeVisible();
  const added = within(section).getByRole("row", { name: /case_manager \(added\)/ });
  expect(within(added).getAllByRole("cell").map((c) => c.textContent)).toEqual(["no", "yes"]);
  expect(within(section).getByRole("row", { name: /^legal_reviewer yes yes$/ })).toBeVisible();
  expect(section).toHaveTextContent("Proposed by Ann · ann@acme.example.");
  expect(screen.getByRole("button", { name: "Approve" })).toBeVisible();
});

test("a new invite's card says the person will read every run, and works without looked-up people", () => {
  render(
    <ApprovalCard
      approval={approval({
        tool: "gawe.people.apply",
        preparation: {
          people_change: peopleChangePrep({ kind: "invite", subject: null, email: "eve@acme.example", display_name: "Eve", roles_before: [], roles_after: ["legal_reviewer"], roles_added: ["legal_reviewer"] }),
        },
      })}
    />,
  );
  const section = screen.getByRole("region", { name: "People change" });
  expect(section).toHaveTextContent("Invite Eve · eve@acme.example as a new person. Once they sign in, they can read every run");
  expect(section).toHaveTextContent("Proposed by u-ann.");
});

test("an ordinary approval shows no people section", () => {
  render(<ApprovalCard approval={approval()} />);
  expect(screen.queryByRole("region", { name: "People change" })).not.toBeInTheDocument();
});

test("the navigation links to people only for those who may read them", () => {
  const { rerender } = render(<Shell me={{ user_id: "s", tenant_id: "t1", roles: ["security_admin"] }}>x</Shell>);
  expect(screen.getByRole("link", { name: "People" })).toBeVisible();
  rerender(<Shell me={{ user_id: "b", tenant_id: "t1", roles: ["legal_reviewer"] }}>x</Shell>);
  expect(screen.queryByRole("link", { name: "People" })).not.toBeInTheDocument();
});
