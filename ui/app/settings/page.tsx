import Link from "next/link";
import { Shell } from "@/components/Shell";
import { relativeTime } from "@/lib/format";
import { lookUpPeople } from "@/lib/people";
import { personLabel } from "@/lib/person-label";
import { requireSession } from "@/lib/session";
import { canProposeSettings, canReadSettings, display, fieldsFor, initialValue } from "@/lib/settings-view";
import { ProposeForm } from "./ProposeForm";

export const dynamic = "force-dynamic";

const STATE_TONE: Record<string, string> = {
  active: "tone-good",
  proposed: "tone-wait",
  rejected: "tone-bad",
  superseded: "tone-neutral",
  retired: "tone-neutral",
};

export default async function SettingsPage() {
  const { client, me } = await requireSession();
  if (!canReadSettings(me.roles)) {
    return (
      <Shell me={me}>
        <h1>Settings</h1>
        <p>The company&apos;s settings are for admins and security approvers.</p>
      </Shell>
    );
  }
  const view = await client.settings();
  const fields = fieldsFor(view.schema);
  const people = await lookUpPeople(
    client.people,
    view.versions.flatMap((v) => [v.proposed_by, v.decided_by]),
  );
  const who = (id: string | null) => (id === null ? "" : personLabel(id, people, "line").text);
  return (
    <Shell me={me}>
      <h1>Settings</h1>
      <p className="muted">
        {view.app.replace(/_/g, " ")}, version {view.active.version}. A change is a new version: an
        admin proposes it, a security approver who isn&apos;t the proposer approves it, and it applies
        to runs started after that. Runs already going keep the version they started with.
      </p>
      <section className="card" aria-label="Active settings">
        <h2>Active</h2>
        <table>
          <tbody>
            {fields.map((field) => (
              <tr key={field.name}>
                <th scope="row">{field.label}</th>
                <td>{display(view.active.settings[field.name])}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>
      {canProposeSettings(me.roles) && (
        <ProposeForm
          fields={fields}
          initial={Object.fromEntries(
            fields.map((f) => [f.name, initialValue(f, view.active.settings[f.name])]),
          )}
        />
      )}
      <section className="card" aria-label="Versions">
        <h2>Versions</h2>
        <ul>
          {view.versions.map((v) => (
            <li key={v.version}>
              Version {v.version} <span className={`badge ${STATE_TONE[v.state] ?? ""}`}>{v.state}</span>{" "}
              {v.base_version === null
                ? "from the settings file or the defaults"
                : `replacing version ${v.base_version}, proposed by ${who(v.proposed_by)}`}
              {v.decided_by ? `, decided by ${who(v.decided_by)}` : ""} · {relativeTime(v.created_at)}
              {v.run_id && (
                <>
                  {" "}· <Link href={`/runs/${encodeURIComponent(v.run_id)}`}>run</Link>
                </>
              )}
            </li>
          ))}
        </ul>
      </section>
    </Shell>
  );
}
