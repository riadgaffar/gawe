import assert from "node:assert/strict";
import { test } from "node:test";
import { approval } from "./render-fixtures.ts";
import { change, member, members, peopleChangePrep, preview } from "./people-fixtures.ts";
import {
  canProposePeople,
  canReadPeople,
  cardHeadline,
  changeText,
  hasGoverningPair,
  peopleChange,
  previewLines,
  readPeopleForm,
  readRoles,
  refusalText,
  roleRows,
  subjectLabel,
  suggestedRoles,
} from "../lib/people-view.ts";

test("admins and security approvers read people; only admins propose", () => {
  assert.equal(canReadPeople(["admin"]), true);
  assert.equal(canReadPeople(["security_admin"]), true);
  assert.equal(canReadPeople(["case_manager", "legal_reviewer"]), false);
  assert.equal(canProposePeople(["admin"]), true);
  assert.equal(canProposePeople(["security_admin"]), false);
});

test("a governing pair is an active admin and a different active security approver", () => {
  assert.equal(hasGoverningPair(members()), true);
  // One person holding both roles is not a pair.
  assert.equal(hasGoverningPair([member({ roles: ["admin", "security_admin"] })]), false);
  // Neither invited nor disabled people count.
  assert.equal(
    hasGoverningPair([member(), member({ user_id: "u-bo", roles: ["security_admin"], status: "invited" })]),
    false,
  );
  assert.equal(
    hasGoverningPair([member(), member({ user_id: "u-bo", roles: ["security_admin"], status: "disabled" })]),
    false,
  );
  // Two admins, one of them also security_admin: still a pair.
  assert.equal(
    hasGoverningPair([member(), member({ user_id: "u-bo", roles: ["admin", "security_admin"] })]),
    true,
  );
});

test("suggested roles are the engine's and every role held, each once", () => {
  assert.deepEqual(suggestedRoles(members()), ["admin", "case_manager", "legal_reviewer", "security_admin"]);
});

test("roles are read from commas, spaces and lines, each once", () => {
  assert.deepEqual(readRoles(" legal_reviewer, case_manager\nlegal_reviewer ", "Roles"), {
    roles: ["legal_reviewer", "case_manager"],
    errors: [],
  });
  assert.deepEqual(readRoles("", "Roles"), { roles: [], errors: [] });
});

test("a bad role name or too many roles is caught before the API is asked", () => {
  assert.match(readRoles("Legal-Reviewer", "Roles to add").errors[0] ?? "", /^Roles to add: a role name is lowercase/);
  assert.match(readRoles("1st", "Roles").errors[0] ?? "", /lowercase letters/);
  const many = Array.from({ length: 33 }, (_, i) => `r${i}`).join(",");
  assert.deepEqual(readRoles(many, "Roles").errors, ["Roles: at most 32 roles at a time."]);
});

test("every refusal code has words, none with an email, and unknown codes get a plain line", () => {
  for (const code of [
    "unknown_person", "not_a_person", "self_change", "unknown_role", "bad_role_name", "bad_email",
    "bad_name", "bad_request", "already_linked", "person_disabled", "already_active", "no_change",
    "no_governing_pair", "invite_pending", "person_changed", "people_need_oidc", "validation_error",
  ]) {
    const text = refusalText(code);
    assert.notEqual(text, "The change was refused.", code);
    assert.doesNotMatch(text, /@/, code);
  }
  assert.equal(refusalText("something_new"), "The change was refused.");
});

test("the preview says the roles before and after and what each added role does", () => {
  assert.deepEqual(previewLines(preview()), [
    "Roles before: legal_reviewer. After: case_manager, legal_reviewer.",
    "case_manager: approves under undo-needs-case-manager (An undo needs a case manager); can run crm.restore_assessment.",
  ]);
  assert.deepEqual(
    previewLines(
      preview({
        roles_before: [],
        roles_after: ["auditor"],
        added_roles: [{ role: "auditor", approves: [], requires: [], marks_done: ["it.grant_access"] }],
        reads_every_run: true,
      }),
    ),
    [
      "Roles before: (none). After: auditor.",
      "auditor: marks done it.grant_access.",
      "Once active, they can read every run in the company.",
    ],
  );
  assert.match(
    previewLines(preview({ added_roles: [{ role: "admin", approves: [], requires: [], marks_done: [] }] }))[1] ?? "",
    /^admin: nothing loaded now checks it\.$/,
  );
});

test("a history line names the kind and the roles, and a refusal's reason", () => {
  assert.equal(changeText(change()), "Change roles: add case_manager");
  assert.equal(
    changeText(change({ roles_added: ["a"], roles_removed: ["b"] })),
    "Change roles: add a; remove b",
  );
  assert.equal(changeText(change({ kind: "disable", roles_added: [] })), "Disable");
  assert.equal(
    changeText(change({ state: "refused", code: "person_changed" })),
    "Change roles: add case_manager (The person changed since the page was loaded. Reload and try again.)",
  );
});

test("a people approval's change is read only from the people tool's preparation", () => {
  const prep = peopleChangePrep();
  assert.deepEqual(peopleChange(approval({ tool: "gawe.people.apply", preparation: { people_change: prep } })), prep);
  assert.equal(peopleChange(approval({ tool: "crm.write_assessment", preparation: { people_change: prep } })), null);
  assert.equal(peopleChange(approval({ tool: "gawe.people.apply", preparation: {} })), null);
  assert.equal(
    peopleChange(approval({ tool: "gawe.people.apply", preparation: { people_change: { kind: "roles" } } })),
    null,
  );
});

test("the person is shown with something they can't choose beside any name", () => {
  assert.equal(subjectLabel(peopleChangePrep()), "Cy · cy@acme.example");
  assert.equal(subjectLabel(peopleChangePrep({ display_name: null })), "cy@acme.example");
  assert.equal(subjectLabel(peopleChangePrep({ email: null })), "Cy · u-cy");
  assert.equal(subjectLabel(peopleChangePrep({ email: null, subject: null })), "Cy · (no email)");
});

test("role rows list every role before or after, sorted", () => {
  assert.deepEqual(roleRows(peopleChangePrep({ roles_before: ["b", "c"], roles_after: ["a", "b"] })), [
    { role: "a", before: false, after: true },
    { role: "b", before: true, after: true },
    { role: "c", before: true, after: false },
  ]);
});

test("the headline says what approving does, and when it makes someone read every run", () => {
  assert.equal(cardHeadline(peopleChangePrep()), "Change the roles of Cy · cy@acme.example.");
  assert.match(
    cardHeadline(peopleChangePrep({ kind: "invite", subject: null, display_name: null, email: "eve@acme.example" })),
    /^Invite eve@acme\.example as a new person\. Once they sign in, they can read every run/,
  );
  assert.match(cardHeadline(peopleChangePrep({ kind: "invite" })), /^Update the invite for Cy/);
  assert.match(cardHeadline(peopleChangePrep({ kind: "enable" })), /^Enable Cy · cy@acme\.example again\. Once active/);
});

function form(fields: Record<string, string | string[]>) {
  const get = (name: string) => {
    const v = fields[name];
    return typeof v === "string" ? v : "";
  };
  const getAll = (name: string) => {
    const v = fields[name];
    return Array.isArray(v) ? v : typeof v === "string" ? [v] : [];
  };
  return readPeopleForm(get, getAll);
}

test("an invite sends the email, the name if given, and the roles", () => {
  assert.deepEqual(form({ kind: "invite", email: " eve@acme.example ", name: "", add: "legal_reviewer" }), {
    input: { kind: "invite", email: "eve@acme.example", add: ["legal_reviewer"] },
    errors: [],
  });
  assert.deepEqual(form({ kind: "invite", email: "eve@acme.example", name: " Eve ", add: "" }).input, {
    kind: "invite",
    email: "eve@acme.example",
    name: "Eve",
    add: [],
  });
});

test("an invite needs an email, and carries no user id or removals", () => {
  assert.deepEqual(form({ kind: "invite", email: "eve", add: "" }), {
    input: null,
    errors: ["Email: enter an email address."],
  });
  const read = form({ kind: "invite", email: "eve@acme.example", user_id: "u-cy", remove: ["admin"] });
  assert.equal(read.input?.user_id, undefined);
  assert.equal(read.input?.remove, undefined);
});

test("a role change names the person and adds or removes something", () => {
  assert.deepEqual(form({ kind: "roles", user_id: "u-cy", add: "case_manager", remove: ["legal_reviewer", "legal_reviewer"] }), {
    input: { kind: "roles", user_id: "u-cy", add: ["case_manager"], remove: ["legal_reviewer"] },
    errors: [],
  });
  assert.deepEqual(form({ kind: "roles", user_id: "u-cy", add: "" }).errors, ["Add or remove at least one role."]);
  assert.deepEqual(form({ kind: "roles", user_id: "u-cy", add: "Bad" }).errors, [
    "Roles to add: a role name is lowercase letters, digits and _, starting with a letter.",
  ]);
  assert.deepEqual(form({ kind: "roles", add: "x" }), { input: null, errors: ["Choose a person."] });
});

test("disable and enable send only the kind and the person", () => {
  assert.deepEqual(form({ kind: "disable", user_id: "u-cy", add: "admin", email: "x@y" }).input, {
    kind: "disable",
    user_id: "u-cy",
  });
  assert.deepEqual(form({ kind: "enable", user_id: "u-di" }).input, { kind: "enable", user_id: "u-di" });
});

test("an unknown kind is refused before the API is asked", () => {
  assert.deepEqual(form({ kind: "delete", user_id: "u-cy" }), { input: null, errors: ["Choose what to change."] });
});
