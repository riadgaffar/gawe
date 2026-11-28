import Link from "next/link";
import type { SettingsChange } from "@/lib/api-types";
import { dryRunModel, wasNow } from "@/lib/settings-view";

/** M30: what a settings approval changes, and what the dry run found, before the decision. */
export function SettingsChangeCard({ change }: { change: SettingsChange }) {
  const rows = wasNow(change);
  const dry = change.dry_run ? dryRunModel(change.dry_run) : null;
  return (
    <section className="stack" aria-label="Settings change">
      <p className="notice wait">
        Version {change.version} of the {change.app.replace(/_/g, " ")} settings, replacing version{" "}
        {change.base_version}. Approving applies it to runs started afterwards; runs already going keep
        their version.
      </p>
      <table>
        <thead>
          <tr>
            <th>Setting</th>
            <th>Was</th>
            <th>Now</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.field} className={row.changed ? "changed" : undefined}>
              <th scope="row">{row.field}{row.changed ? " (changed)" : ""}</th>
              <td>{row.was}</td>
              <td>{row.now}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {dry ? (
        <div aria-label="Dry run">
          <strong>Dry run</strong> <span className="muted">{dry.headline}</span>
          {dry.counts.length > 0 && (
            <ul>
              {dry.counts.map((c) => <li key={c}>{c}</li>)}
            </ul>
          )}
          {dry.steps.length > 0 && (
            <ul aria-label="Decisions that would change">
              {dry.steps.map((s) => (
                <li key={s.key}>
                  {s.text} · <Link href={`/runs/${encodeURIComponent(s.runId)}`}>run</Link>
                </li>
              ))}
            </ul>
          )}
          {dry.more > 0 && <p className="muted">and {dry.more} more not listed.</p>}
          {dry.inProgress.length > 0 && (
            <>
              <p>Runs still going, which keep their version:</p>
              <ul aria-label="Runs that keep their version">
                {dry.inProgress.map((r) => (
                  <li key={r.runId}>
                    <Link href={`/runs/${encodeURIComponent(r.runId)}`}>{r.runId}</Link>: {r.text}
                  </li>
                ))}
              </ul>
            </>
          )}
          <p className="muted">{dry.note}</p>
        </div>
      ) : (
        <p className="muted">No dry run was saved with this proposal.</p>
      )}
    </section>
  );
}
