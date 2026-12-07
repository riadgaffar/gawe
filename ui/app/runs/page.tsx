import Link from "next/link";
import { Shell } from "@/components/Shell";
import { Person } from "@/components/Person";
import { StatusBadge } from "@/components/StatusBadge";
import { relativeTime } from "@/lib/format";
import { lookUpPeople } from "@/lib/people";
import { requireSession } from "@/lib/session";
import { ApiError } from "@/lib/api-client";
import { StartRunForm } from "./StartRunForm";

export const dynamic = "force-dynamic";

export default async function RunsPage() {
  const { client, me } = await requireSession();
  const runs = await client.listRuns();
  // An API from before /v1/profiles answers 404: offer every sample, as before.
  const profiles = await client.profiles().catch(() => null);
  const inputModes = await client.profileInputs().catch((error: unknown) => {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  });
  const people = await lookUpPeople(client.people, runs.map((run) => run.acting_user_id));
  return (
    <Shell me={me}>
      <h1>Runs</h1>
      <StartRunForm profiles={profiles} inputModes={inputModes} />
      <h2>Recent runs</h2>
      {runs.length === 0 ? (
        <p className="muted">No runs yet.</p>
      ) : (
        <table>
          <thead>
            <tr><th>Objective</th><th>Status</th><th>Started by</th><th>Started</th></tr>
          </thead>
          <tbody>
            {runs.map((run) => (
              <tr key={run.run_id}>
                <td><Link href={`/runs/${encodeURIComponent(run.run_id)}`}>{run.objective}</Link></td>
                <td><StatusBadge status={run.status} /></td>
                <td><Person id={run.acting_user_id} people={people} place="table" /></td>
                <td>{relativeTime(run.created_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Shell>
  );
}
