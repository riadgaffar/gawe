"use client";
import Link from "next/link";
import { RecordEvidenceCard } from "@/components/RecordEvidenceCard";
import { useActionState } from "react";
import { decide, type ActionState } from "@/app/actions";
import { ModelModeLabel } from "@/components/ModelModeLabel";
import { Notice } from "@/components/Notice";
import { PeopleChangeCard } from "@/components/PeopleChangeCard";
import { SettingsChangeCard } from "@/components/SettingsChangeCard";
import { SubmitButton } from "@/components/SubmitButton";
import type { ApprovalView } from "@/lib/api-types";
import { approvalCardModel } from "@/lib/approval-view";
import { relativeTime } from "@/lib/format";
import { NOBODY, type People } from "@/lib/people";
import { peopleChange } from "@/lib/people-view";
import { settingsChange } from "@/lib/settings-view";

// `requestedBy` is the requester as the page labelled them (M36); without it, the user id.
// `people` is what the page looked up, for a people change's proposer (M33).
export function ApprovalCard({
  approval,
  requestedBy,
  people = NOBODY,
}: {
  approval: ApprovalView;
  requestedBy?: string;
  people?: People;
}) {
  const [state, action] = useActionState<ActionState, FormData>(decide, null);
  const done = Boolean(state?.ok);
  const card = approvalCardModel(approval);
  const change = settingsChange(approval);
  const person = peopleChange(approval);
  return (
    <form action={action} className="card stack">
      <div className="row">
        <h2><code>{approval.tool}</code></h2>
        <span className="badge tone-wait">{approval.risk_tier} risk</span>
        <span className="muted">needs {approval.approver_role}</span>
      </div>
      <ModelModeLabel mode={approval.model_mode} />
      <p>{approval.reason}</p>
      {approval.tool === "crm.restore_assessment" && <p className="notice wait">
        Restore the previous rating shown below. Later actions and their effects stay as they are.
      </p>}
      {change && <SettingsChangeCard change={change} />}
      {person && <PeopleChangeCard change={person} people={people} />}
      <p className="muted">
        Requested by {requestedBy ?? approval.requested_by} {relativeTime(approval.requested_at)} · expires{" "}
        {relativeTime(approval.expires_at)} ·{" "}
        <Link href={`/runs/${encodeURIComponent(approval.run_id)}`}>run</Link> · step {approval.step_id}
      </p>
      <div>
        <strong>Exactly what will run</strong>
        <dl>
          {card.typed.map((row) => (
            <div key={row.path}>
              <dt><code>{row.path}</code></dt>
              <dd>
                {row.table ? (
                  <table>
                    <thead>
                      <tr>{row.table.columns.map((c) => <th key={c}><code>{c}</code></th>)}</tr>
                    </thead>
                    <tbody>
                      {row.table.rows.map((cells, i) => (
                        <tr key={i}>{cells.map((cell, j) => <td key={j}>{cell}</td>)}</tr>
                      ))}
                    </tbody>
                  </table>
                ) : (
                  row.display
                )}
              </dd>
            </div>
          ))}
        </dl>
      </div>
      <RecordEvidenceCard card={card.records} />
      {card.history.length > 0 && (
        <div>
          <strong>Earlier actions on the same subject</strong>{" "}
          <span className="muted">(what the rule counted, oldest first)</span>
          <ul>
            {card.history.map((row) => (
              <li key={row.key}>
                {row.text} · <Link href={`/runs/${encodeURIComponent(row.runId)}`}>run</Link>
              </li>
            ))}
          </ul>
        </div>
      )}
      <div>
        <strong>Action hash</strong> <span className="muted">(your decision is bound to this)</span>
        <pre>{card.actionHash}</pre>
      </div>
      <div>
        <strong>Compared with the last approved call</strong> <span className="muted">{card.difference.summary}</span>
        {card.difference.rows.length > 0 && (
          <ul>
            {card.difference.rows.map((row) => <li key={row}>{row}</li>)}
          </ul>
        )}
      </div>
      {card.freeText.map((section) => (
        <details key={section.path}>
          <summary><code>{section.path}</code> {section.header}</summary>
          <pre>{section.content}</pre>
        </details>
      ))}
      <input type="hidden" name="approval_id" value={approval.approval_id} />
      <input type="hidden" name="action_hash" value={approval.action_hash} />
      <label>
        Reason (optional)
        <input
          name="comment"
          maxLength={2000}
          disabled={done}
          aria-describedby={`reason-note-${approval.approval_id}`}
        />
      </label>
      {/* M34: the reason is shown on the run, so say who will read it before it is written. */}
      <p className="muted" id={`reason-note-${approval.approval_id}`}>
        Visible to everyone who can access this run, including authorized API clients.
      </p>
      <Notice state={state} />
      {!done && (
        <div className="row">
          <SubmitButton name="decision" value="approved">Approve</SubmitButton>
          <SubmitButton name="decision" value="rejected" className="danger">Reject</SubmitButton>
        </div>
      )}
    </form>
  );
}
