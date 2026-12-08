// M33: the People page's and the people approval card's view helpers. Pure, so they run under the
// plain Node test runner. The API checks every proposal again (and the database function checks
// it once more when it applies); these only shape the form and read what the API returned.
import type {
  ApprovalView,
  MemberView,
  PeopleChange,
  PeopleChangeInput,
  PeopleChangeKind,
  PeopleChangeView,
  PeoplePreviewView,
} from "./api-types.ts";
import type { People } from "./people.ts";

export const PEOPLE_MANAGERS = ["admin", "security_admin"];
export const PROPOSER_ROLE = "admin";
export const APPROVER_ROLE = "security_admin";
// The engine's own roles: always grantable, whatever the loaded apps use (D4).
export const ENGINE_ROLES = ["admin", "security_admin", "case_manager"];
export const MAX_ROLES = 32; // the API's limit for each of add and remove

const ROLE_NAME = /^[a-z][a-z0-9_]{0,63}$/;

export function canReadPeople(roles: string[]): boolean {
  return roles.some((r) => PEOPLE_MANAGERS.includes(r));
}

export function canProposePeople(roles: string[]): boolean {
  return roles.includes(PROPOSER_ROLE);
}

/** D4: an active admin and a different active security_admin. One person holding both isn't a
 * pair: nobody approves their own proposal. Without one, nothing changes through the API. */
export function hasGoverningPair(members: MemberView[]): boolean {
  const active = members.filter((m) => m.status === "active");
  const admins = active.filter((m) => m.roles.includes(PROPOSER_ROLE)).map((m) => m.user_id);
  const approvers = active.filter((m) => m.roles.includes(APPROVER_ROLE)).map((m) => m.user_id);
  return admins.some((a) => approvers.some((s) => s !== a));
}

/** Roles to suggest in the form: the engine's and every role someone holds now. Only a
 * suggestion: the API knows which roles the loaded rules and tools use, and refuses the rest. */
export function suggestedRoles(members: MemberView[]): string[] {
  return [...new Set([...ENGINE_ROLES, ...members.flatMap((m) => m.roles)])].sort();
}

export type RolesRead = { roles: string[]; errors: string[] };

/** Role names from a text field: separated by commas, spaces or new lines; each once. */
export function readRoles(raw: string, label: string): RolesRead {
  const names = [...new Set(raw.split(/[\s,]+/).map((r) => r.trim()).filter(Boolean))];
  const bad = names.filter((r) => !ROLE_NAME.test(r));
  const errors: string[] = [];
  if (bad.length) {
    errors.push(`${label}: a role name is lowercase letters, digits and _, starting with a letter.`);
  }
  if (names.length > MAX_ROLES) errors.push(`${label}: at most ${MAX_ROLES} roles at a time.`);
  return { roles: names, errors };
}

export const PEOPLE_KINDS: PeopleChangeKind[] = ["invite", "roles", "disable", "enable"];

export type PeopleFormRead = { input: PeopleChangeInput | null; errors: string[] };

/** A people form's request: the kind, the person by user id or an invite's email, and the
 * roles. Only the fields that belong to the kind are sent; the API checks the rest. */
export function readPeopleForm(
  get: (name: string) => string,
  getAll: (name: string) => string[],
): PeopleFormRead {
  const kind = get("kind") as PeopleChangeKind;
  if (!PEOPLE_KINDS.includes(kind)) return { input: null, errors: ["Choose what to change."] };
  const input: PeopleChangeInput = { kind };
  const errors: string[] = [];
  if (kind === "invite") {
    const email = get("email").trim();
    if (!email.includes("@")) errors.push("Email: enter an email address.");
    input.email = email;
    const name = get("name").trim();
    if (name) input.name = name;
  } else {
    const userId = get("user_id");
    if (!userId) return { input: null, errors: ["Choose a person."] };
    input.user_id = userId;
  }
  if (kind === "invite" || kind === "roles") {
    const add = readRoles(get("add"), kind === "invite" ? "Roles" : "Roles to add");
    errors.push(...add.errors);
    input.add = add.roles;
  }
  if (kind === "roles") {
    input.remove = [...new Set(getAll("remove"))];
    if (!input.add?.length && !input.remove.length) errors.push("Add or remove at least one role.");
  }
  return { input: errors.length ? null : input, errors };
}

const KIND_TEXT: Record<PeopleChangeKind, string> = {
  invite: "Invite",
  roles: "Change roles",
  disable: "Disable",
  enable: "Enable",
};

export function kindText(kind: string): string {
  return KIND_TEXT[kind as PeopleChangeKind] ?? kind;
}

// The API's refusal codes in words. A refusal never carries an email or a name, so neither do
// these.
const REFUSALS: Record<string, string> = {
  unknown_person: "There is no such person in this company.",
  not_a_person: "Only people are changed here, not scripts.",
  self_change: "Nobody proposes a change to themselves. Ask another admin.",
  unknown_role: "Nothing in the loaded rules or tools uses one of those roles, so it can't be granted.",
  bad_role_name: "A role name is lowercase letters, digits and _, starting with a letter.",
  bad_email: "That is not an email address.",
  bad_name: "That name can't be used.",
  bad_request: "That change doesn't fit its kind.",
  already_linked: "That person has already signed in. Change their roles instead.",
  person_disabled: "That person is disabled. Enable them instead.",
  already_active: "That person is active. Change their roles instead.",
  no_change: "Nothing would change: the person already has exactly that.",
  no_governing_pair:
    "The company must keep an active admin and a different active security admin. This change would leave it without them.",
  invite_pending: "An invite for that email is already waiting for approval.",
  person_changed: "The person changed since the page was loaded. Reload and try again.",
  people_need_oidc: "People are managed here only when GAWE signs people in with OIDC.",
  validation_error:
    "Something in the change is too long: an email is at most 320 characters, a name 200, and at most 32 roles are added or removed at a time.",
};

export function refusalText(code: string): string {
  return REFUSALS[code] ?? "The change was refused.";
}

/** What an approved or applied proposal means, in lines, from the API's preview. */
export function previewLines(preview: PeoplePreviewView): string[] {
  const list = (roles: string[]) => (roles.length ? roles.join(", ") : "(none)");
  const lines = [`Roles before: ${list(preview.roles_before)}. After: ${list(preview.roles_after)}.`];
  for (const use of preview.added_roles) {
    const parts: string[] = [];
    if (use.approves.length) {
      parts.push(`approves under ${use.approves.map((a) => `${a.rule_id} (${a.reason})`).join("; ")}`);
    }
    if (use.requires.length) parts.push(`can run ${use.requires.join(", ")}`);
    if (use.marks_done.length) parts.push(`marks done ${use.marks_done.join(", ")}`);
    lines.push(`${use.role}: ${parts.length ? parts.join("; ") : "nothing loaded now checks it"}.`);
  }
  if (preview.reads_every_run) lines.push("Once active, they can read every run in the company.");
  return lines;
}

const STATE_TONE: Record<string, string> = {
  applied: "tone-good",
  proposed: "tone-wait",
  rejected: "tone-bad",
  refused: "tone-bad",
  expired: "tone-neutral",
  cancelled: "tone-neutral",
  superseded: "tone-neutral",
};

export function stateTone(state: string): string {
  return STATE_TONE[state] ?? "";
}

const STATUS_TONE: Record<string, string> = {
  active: "tone-good",
  invited: "tone-wait",
  disabled: "tone-neutral",
};

export function statusTone(status: string): string {
  return STATUS_TONE[status] ?? "";
}

/** The members as the page labels people: by name, with the email and id beside it (M36). */
export function peopleFrom(members: MemberView[]): People {
  return new Map(
    members.map((m) => [m.user_id, { user_id: m.user_id, kind: "person" as const, name: m.name, email: m.email }]),
  );
}

/** One history line, without who proposed it (the page labels them). */
export function changeText(change: PeopleChangeView): string {
  const details: string[] = [];
  if (change.roles_added.length) details.push(`add ${change.roles_added.join(", ")}`);
  if (change.roles_removed.length) details.push(`remove ${change.roles_removed.join(", ")}`);
  let text = details.length ? `${kindText(change.kind)}: ${details.join("; ")}` : kindText(change.kind);
  if (change.state === "refused" && change.code) text += ` (${refusalText(change.code)})`;
  return text;
}

/** The people change a people approval carries, or null for any other approval. */
export function peopleChange(approval: ApprovalView): PeopleChange | null {
  if (approval.tool !== "gawe.people.apply") return null;
  const found = approval.preparation?.people_change;
  if (!found || typeof found !== "object") return null;
  const change = found as PeopleChange;
  return Array.isArray(change.roles_before) && Array.isArray(change.roles_after) ? change : null;
}

/** The person a people approval is about, always with something they can't choose (the email,
 * or the user id) beside a name. */
export function subjectLabel(change: PeopleChange): string {
  const fixed = change.email ?? change.subject ?? "(no email)";
  return change.display_name ? `${change.display_name} · ${fixed}` : fixed;
}

export type RoleRow = { role: string; before: boolean; after: boolean };

/** Every role the person has before or after, and which changes. */
export function roleRows(change: Pick<PeopleChange, "roles_before" | "roles_after">): RoleRow[] {
  const roles = [...new Set([...change.roles_before, ...change.roles_after])].sort();
  return roles.map((role) => ({
    role,
    before: change.roles_before.includes(role),
    after: change.roles_after.includes(role),
  }));
}

export function cardHeadline(change: PeopleChange): string {
  const who = subjectLabel(change);
  if (change.kind === "invite") {
    return change.subject === null
      ? `Invite ${who} as a new person. Once they sign in, they can read every run in the company.`
      : `Update the invite for ${who}, who hasn't signed in yet.`;
  }
  if (change.kind === "enable") {
    return `Enable ${who} again. Once active, they can read every run in the company.`;
  }
  if (change.kind === "disable") return `Disable ${who}.`;
  return `Change the roles of ${who}.`;
}
