"use client";
import Link from "next/link";
import { useActionState } from "react";
import { proposePeople, type ActionState } from "@/app/actions";
import { Notice } from "@/components/Notice";
import { SubmitButton } from "@/components/SubmitButton";

export const ROLES_LIST_ID = "people-roles";

function Result({ state }: { state: ActionState }) {
  return (
    <>
      <Notice state={state} />
      {state?.problems && state.problems.length > 0 && (
        <ul aria-label="Problems">
          {state.problems.map((p) => <li key={p}>{p}</li>)}
        </ul>
      )}
      {state?.lines && state.lines.length > 0 && (
        <ul aria-label="What the change means">
          {state.lines.map((line) => <li key={line}>{line}</li>)}
        </ul>
      )}
      {state?.link && <p><Link href={state.link}>Open the approval run</Link></p>}
    </>
  );
}

/** The roles field: free text, with the roles the page knows of as suggestions. The API refuses
 * a role nothing loaded uses. */
function AddRoles({ label }: { label: string }) {
  return (
    <label>
      {label} <span className="muted">(separated by commas)</span>
      <input name="add" list={ROLES_LIST_ID} autoComplete="off" />
    </label>
  );
}

export function InviteForm() {
  const [state, action] = useActionState<ActionState, FormData>(proposePeople, null);
  return (
    <form action={action} className="card stack" aria-label="Invite someone">
      <h2>Invite someone</h2>
      <p className="muted">
        They get these roles when they first sign in with the email they were invited with. A
        security approver who isn&apos;t you approves the invite first.
      </p>
      <input type="hidden" name="kind" value="invite" />
      <label>
        Email
        <input name="email" type="email" maxLength={320} autoComplete="off" />
      </label>
      <label>
        Name <span className="muted">(optional, shown until they sign in)</span>
        <input name="name" maxLength={200} autoComplete="off" />
      </label>
      <AddRoles label="Roles" />
      <Result state={state} />
      <div className="row">
        <SubmitButton formNoValidate>Propose the invite</SubmitButton>
      </div>
    </form>
  );
}

export function ChangeRolesForm({
  userId,
  label,
  roles,
}: {
  userId: string;
  label: string;
  roles: string[];
}) {
  const [state, action] = useActionState<ActionState, FormData>(proposePeople, null);
  return (
    <form action={action} className="stack" aria-label={`Change the roles of ${label}`}>
      <input type="hidden" name="kind" value="roles" />
      <input type="hidden" name="user_id" value={userId} />
      <AddRoles label="Roles to add" />
      {roles.length > 0 && (
        <fieldset>
          <legend>Roles to remove</legend>
          {roles.map((role) => (
            <label key={role} className="row">
              <input type="checkbox" name="remove" value={role} />
              {role}
            </label>
          ))}
        </fieldset>
      )}
      <p className="muted">
        Removing applies at once. Adding waits for a security approver who isn&apos;t you or them.
      </p>
      <Result state={state} />
      <div className="row">
        <SubmitButton formNoValidate>Propose</SubmitButton>
      </div>
    </form>
  );
}

export function StatusForm({
  userId,
  label,
  disabled,
}: {
  userId: string;
  label: string;
  disabled: boolean;
}) {
  const [state, action] = useActionState<ActionState, FormData>(proposePeople, null);
  const kind = disabled ? "enable" : "disable";
  return (
    <form action={action} className="stack" aria-label={`${disabled ? "Enable" : "Disable"} ${label}`}>
      <input type="hidden" name="kind" value={kind} />
      <input type="hidden" name="user_id" value={userId} />
      <p className="muted">
        {disabled
          ? "Enabling waits for a security approver. Once active, they can read every run in the company."
          : "Disabling applies at once: their sessions stop working on the next request."}
      </p>
      <Result state={state} />
      <div className="row">
        <SubmitButton className={disabled ? undefined : "danger"}>
          {disabled ? "Propose enabling" : "Disable now"}
        </SubmitButton>
      </div>
    </form>
  );
}
