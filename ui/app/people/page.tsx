import Link from "next/link";
import { Shell } from "@/components/Shell";
import { ApiError } from "@/lib/api-client";
import type { MemberView, PeopleChangeView } from "@/lib/api-types";
import { relativeTime } from "@/lib/format";
import {
  canProposePeople,
  canReadPeople,
  changeText,
  hasGoverningPair,
  peopleFrom,
  refusalText,
  stateTone,
  statusTone,
  suggestedRoles,
} from "@/lib/people-view";
import { personLabel } from "@/lib/person-label";
import { requireSession } from "@/lib/session";
import { ChangeRolesForm, InviteForm, ROLES_LIST_ID, StatusForm } from "./PeopleForms";

export const dynamic = "force-dynamic";

export default async function PeoplePage() {
  const { client, me } = await requireSession();
  if (!canReadPeople(me.roles)) {
    return (
      <Shell me={me}>
        <h1>People</h1>
        <p>The company&apos;s people are for admins and security approvers.</p>
      </Shell>
    );
  }
  let members: MemberView[];
  let changes: PeopleChangeView[];
  try {
    [members, changes] = await Promise.all([client.members(), client.peopleChanges()]);
  } catch (error) {
    if (error instanceof ApiError && error.code === "people_need_oidc") {
      return (
        <Shell me={me}>
          <h1>People</h1>
          <p className="notice wait" role="status">
            {refusalText(error.code)} In token mode, people and their roles come from the tokens
            file, read when the API starts.
          </p>
        </Shell>
      );
    }
    throw error;
  }
  const people = peopleFrom(members);
  const line = (id: string) => personLabel(id, people, "line").text;
  const admin = canProposePeople(me.roles);
  const pair = hasGoverningPair(members);
  return (
    <Shell me={me}>
      <h1>People</h1>
      <p className="muted">
        An admin proposes; a security approver who is neither the proposer nor the person approves
        anything that adds (an invite, a role, enabling someone). Removing a role and disabling
        someone apply at once. Roles are read on every request, so a change counts from the next one.
      </p>
      {!pair && (
        <p className="notice error" role="alert">
          This company has no governing pair: an active admin and a different active security
          approver. Nothing changes here until it has one; an operator sets it up with{" "}
          <code>python -m gawe.admin</code> and <code>--allow-no-governing-pair</code>.
        </p>
      )}
      <datalist id={ROLES_LIST_ID}>
        {suggestedRoles(members).map((role) => <option key={role} value={role} />)}
      </datalist>
      <section className="card" aria-label="Members">
        <h2>Members</h2>
        <table>
          <thead>
            <tr>
              <th>Name</th>
              <th>Email</th>
              <th>Status</th>
              <th>Roles</th>
              {admin && <th>Change</th>}
            </tr>
          </thead>
          <tbody>
            {members.map((m) => {
              const label = line(m.user_id);
              return (
                <tr key={m.user_id}>
                  <th scope="row" title={m.user_id}>{m.name ?? m.email ?? m.user_id}</th>
                  <td>{m.email ?? <span className="muted">(none)</span>}</td>
                  <td>
                    <span className={`badge ${statusTone(m.status)}`}>{m.status}</span>
                    {m.status === "invited" && <span className="muted"> not signed in yet</span>}
                  </td>
                  <td>{m.roles.length ? m.roles.join(", ") : <span className="muted">(none)</span>}</td>
                  {admin && (
                    <td>
                      {m.user_id === me.user_id ? (
                        <span className="muted">You: another admin changes you.</span>
                      ) : pair ? (
                        <details>
                          <summary>Change</summary>
                          <ChangeRolesForm userId={m.user_id} label={label} roles={m.roles} />
                          <StatusForm userId={m.user_id} label={label} disabled={m.status === "disabled"} />
                        </details>
                      ) : null}
                    </td>
                  )}
                </tr>
              );
            })}
          </tbody>
        </table>
      </section>
      {admin && pair && <InviteForm />}
      <section className="card" aria-label="Changes">
        <h2>Changes</h2>
        {changes.length === 0 ? (
          <p className="muted">No changes recorded yet.</p>
        ) : (
          <ul>
            {changes.map((c) => (
              <li key={c.change_id}>
                {changeText(c)} for {c.subject ? line(c.subject) : (c.email ?? "(unknown)")}{" "}
                <span className={`badge ${stateTone(c.state)}`}>{c.state}</span>
                {", "}
                {c.source === "operator" ? "by an operator command" : `proposed by ${c.proposed_by ? line(c.proposed_by) : "(unknown)"}`}
                {" · "}{relativeTime(c.created_at)}
                {c.run_id && (
                  <>
                    {" "}· <Link href={`/runs/${encodeURIComponent(c.run_id)}`}>run</Link>
                  </>
                )}
              </li>
            ))}
          </ul>
        )}
      </section>
    </Shell>
  );
}
