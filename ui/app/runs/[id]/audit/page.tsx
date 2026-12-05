import Link from "next/link";
import { notFound } from "next/navigation";
import { ModelModeLabel } from "@/components/ModelModeLabel";
import { Person } from "@/components/Person";
import { Shell } from "@/components/Shell";
import { ApiError } from "@/lib/api-client";
import { shortHash } from "@/lib/format";
import { lookUpPeople } from "@/lib/people";
import { requireSession } from "@/lib/session";
import { VerifyButton } from "./VerifyButton";

export const dynamic = "force-dynamic";

export default async function AuditPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const { client, me } = await requireSession();
  let events;
  let run;
  try {
    [events, run] = await Promise.all([client.audit(id), client.getRun(id)]);
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) notFound();
    throw error;
  }
  const people = await lookUpPeople(client.people, events.map((event) => event.actor));
  return (
    <Shell me={me}>
      <p><Link href={`/runs/${encodeURIComponent(id)}`}>← Run</Link></p>
      <h1>Audit trail</h1>
      <ModelModeLabel mode={run.model_mode} />
      <p className="muted">
        Each event stores the hash of the one before it. Verifying recomputes the whole chain, so an
        edited or deleted row is detected.
      </p>
      <VerifyButton runId={id} />
      <p className="muted">Names and emails are current; the user id is what the audit trail records.</p>
      {events.length === 0 ? (
        <p className="muted">No events.</p>
      ) : (
        <table>
          <thead>
            <tr><th>#</th><th>Event</th><th>Actor</th><th>Payload hash</th><th>Chain hash</th><th>Time</th></tr>
          </thead>
          <tbody>
            {events.map((event) => (
              <tr key={event.seq}>
                <td>{event.seq}</td>
                <td><code>{event.type}</code></td>
                <td><Person id={event.actor} people={people} place="table" showId /></td>
                <td><code title={event.payload_hash}>{shortHash(event.payload_hash)}</code></td>
                <td><code title={event.hash}>{shortHash(event.hash)}</code></td>
                <td>{new Date(event.ts).toISOString().replace("T", " ").slice(0, 19)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Shell>
  );
}
