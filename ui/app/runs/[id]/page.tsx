import { SourceDocument } from "@/components/SourceDocument";
import { documentRefusal, sourceLabel } from "@/lib/document-view";
import { Fragment } from "react";
import { RecordEvidenceCard } from "@/components/RecordEvidenceCard";
import { refusalCardModel, isRevisionRefusal } from "@/lib/record-evidence";
import { undoCardModel } from "@/lib/undo-view";
import { UndoCard } from "./UndoCard";
import Link from "next/link";
import { notFound } from "next/navigation";
import { ModelModeLabel } from "@/components/ModelModeLabel";
import { Person } from "@/components/Person";
import { Shell } from "@/components/Shell";
import { PolicyBadge, StatusBadge } from "@/components/StatusBadge";
import { StepDecision } from "@/components/StepDecision";
import { StepVoids } from "@/components/StepVoids";
import { CancelSummary } from "@/components/CancelSummary";
import { ApiError } from "@/lib/api-client";
import { conditionsNote, isFinished, relativeTime, shortHash } from "@/lib/format";
import { handoffSummary } from "@/lib/handoff-view";
import { lookUpPeople } from "@/lib/people";
import { requireSession } from "@/lib/session";
import { LiveRefresh } from "./LiveRefresh";
import { RunControls } from "./RunControls";

export const dynamic = "force-dynamic";

export default async function RunPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const { client, me } = await requireSession();
  let run;
  try {
    run = await client.getRun(id);
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) notFound();
    throw error;
  }
  const undoCards = await Promise.all(run.steps.map(async (step) => {
    if (step.tool !== "crm.write_assessment" && step.tool !== "crm.restore_assessment") return null;
    const view = await client.undoView(run.run_id, step.step_id).catch(() => null);
    return undoCardModel(step, view, me.roles, run.profile);
  }));
  const people = await lookUpPeople(client.people, [
    run.acting_user_id,
    ...run.steps.map((step) => step.decision?.decided_by),
    ...run.steps.flatMap((step) => (step.voided_approvals ?? []).map((v) => v.decided_by)),
  ]);
  const finished = isFinished(run.status);
  const canControl = me.user_id === run.acting_user_id || me.roles.includes("admin");
  const waiting = run.steps.some((step) => step.status === "awaiting_approval");
  const handedOff = run.steps.some((step) => step.status === "prepared");
  return (
    <Shell me={me}>
      <LiveRefresh runId={run.run_id} finished={finished} />
      <ModelModeLabel mode={run.model_mode} />
      <p><Link href="/runs">← Runs</Link></p>
      <h1>{run.objective}</h1>
      <p className="row">
        <StatusBadge status={run.status} />
        <span className="muted">
          {run.profile}{run.source_id ? ` · ${sourceLabel(run.profile).toLowerCase()} ${run.source_id}` : ""} · started by <Person id={run.acting_user_id} people={people} place="line" /> {relativeTime(run.created_at)} · plan v{run.plan_version}
        </span>
      </p>
      <SourceDocument reference={run.source_version} />
      {run.error && <p className="notice error">{documentRefusal(run.error) ?? run.error}</p>}
      {run.status === "waiting_verification" && <p className="notice wait">
        Waiting for the target system to confirm the action. No new work will start while confirmation is pending.
      </p>}
      {run.status === "unknown" && <p className="notice error">
        Confirmation could not be established before the deadline. The action may have happened; it will not be resent automatically.
      </p>}
      {waiting && (
        <p className="notice wait">
          A step is waiting for approval. <Link href="/approvals">Open the approval inbox</Link> as someone
          with the required role.
        </p>
      )}
      {handedOff && (
        <p className="notice wait">
          A step is prepared for a person to do by hand; GAWE will not send it.{" "}
          <Link href="/approvals">Open the inbox</Link> as someone with the named role to mark it.
        </p>
      )}
      <CancelSummary cancel={run.cancel} />
      {canControl && !finished && <RunControls runId={run.run_id} />}
      <h2>Steps</h2>
      {run.steps.length === 0 ? (
        <p className="muted">Planning… no steps yet.</p>
      ) : (
        <table>
          <thead>
            <tr><th>Step</th><th>Tool</th><th>Status</th><th>Policy</th><th>Role</th><th>Action hash</th></tr>
          </thead>
          <tbody>
            {run.steps.map((step, index) => (
              <Fragment key={step.step_id}><tr>
                <td>
                  {step.step_id}
                  {step.depends_on.length > 0 && <div className="muted">after {step.depends_on.join(", ")}</div>}
                </td>
                <td><code>{step.tool}</code></td>
                <td>
                  <StatusBadge status={step.status} />
                  <StepDecision decision={step.decision} people={people} />
                  <StepVoids step={step} people={people} />
                  {step.error && <div className="muted">{documentRefusal(step.error) ?? step.error}</div>}
                  {!undoCards[index] && <div className="muted">This action cannot be undone.</div>}
                  {step.handoff && <div className="muted">{handoffSummary(step.handoff, step.status)}</div>}
                  {conditionsNote(step.checked_not_enforced) && (
                    <div className="muted">{conditionsNote(step.checked_not_enforced)}</div>
                  )}
                  {step.verification && !isRevisionRefusal(step.error) && !isRevisionRefusal(step.verification.code) && <details><summary>Verification evidence</summary>
                    <p>Deadline: {step.verification.deadline}</p>
                    <pre>{JSON.stringify(step.verification.evidence, null, 2)}</pre>
                  </details>}
                </td>
                <td>
                  <PolicyBadge outcome={step.policy_outcome} stepStatus={step.status} />
                  {step.policy_rule_ids.length > 0 && <div className="muted">{step.policy_rule_ids.join(", ")}</div>}
                </td>
                <td>{step.handoff?.role ?? step.approver_role ?? "-"}</td>
                <td><code title={step.action_hash ?? ""}>{shortHash(step.action_hash)}</code></td>
              </tr>
              {refusalCardModel(step) && <tr><td colSpan={6}><RecordEvidenceCard card={refusalCardModel(step)} /></td></tr>}
              {undoCards[index] && <tr><td colSpan={6}>
                <UndoCard runId={run.run_id} stepId={step.step_id} card={undoCards[index]!} />
              </td></tr>}
              </Fragment>
            ))}
          </tbody>
        </table>
      )}
      <p><Link href={`/runs/${encodeURIComponent(run.run_id)}/audit`}>Audit trail and verification →</Link></p>
    </Shell>
  );
}
