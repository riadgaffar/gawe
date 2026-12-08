// M33: members, changes, a proposal's preview and a people approval, as the API returns them.
import type { MemberView, PeopleChange, PeopleChangeView, PeoplePreviewView } from "../lib/api-types.ts";

export function member(overrides: Partial<MemberView> = {}): MemberView {
  return {
    user_id: "u-ann",
    email: "ann@acme.example",
    name: "Ann",
    status: "active",
    linked: true,
    roles: ["admin"],
    revision: 3,
    ...overrides,
  };
}

/** A company with a governing pair (Ann, admin; Bo, security_admin) and two others. */
export function members(): MemberView[] {
  return [
    member(),
    member({ user_id: "u-bo", email: "bo@acme.example", name: "Bo", roles: ["security_admin"] }),
    member({ user_id: "u-cy", email: "cy@acme.example", name: "Cy", roles: ["legal_reviewer"] }),
    member({ user_id: "u-di", email: "di@acme.example", name: null, status: "disabled", roles: [] }),
  ];
}

export function change(overrides: Partial<PeopleChangeView> = {}): PeopleChangeView {
  return {
    change_id: "c-1",
    kind: "roles",
    subject: "u-cy",
    email: null,
    name: null,
    roles_added: ["case_manager"],
    roles_removed: [],
    needs_approval: true,
    base_revision: 2,
    proposed_by: "u-ann",
    source: "api",
    run_id: "people/run",
    approval_id: null,
    state: "proposed",
    code: null,
    created_at: "2026-12-07T12:00:00Z",
    settled_at: null,
    ...overrides,
  };
}

export function preview(overrides: Partial<PeoplePreviewView> = {}): PeoplePreviewView {
  return {
    roles_before: ["legal_reviewer"],
    roles_after: ["case_manager", "legal_reviewer"],
    added_roles: [
      {
        role: "case_manager",
        approves: [{ rule_id: "undo-needs-case-manager", reason: "An undo needs a case manager" }],
        requires: ["crm.restore_assessment"],
        marks_done: [],
      },
    ],
    reads_every_run: false,
    ...overrides,
  };
}

export function peopleChangePrep(overrides: Partial<PeopleChange> = {}): PeopleChange {
  return {
    change_id: "c-1",
    kind: "roles",
    subject: "u-cy",
    email: "cy@acme.example",
    display_name: "Cy",
    proposed_by: "u-ann",
    roles_before: ["legal_reviewer"],
    roles_after: ["case_manager", "legal_reviewer"],
    roles_added: ["case_manager"],
    roles_removed: [],
    ...overrides,
  };
}
