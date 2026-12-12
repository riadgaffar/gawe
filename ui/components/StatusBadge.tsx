import { label, policyBadge, toneFor } from "@/lib/format";

export function StatusBadge({ status }: { status: string | null }) {
  if (!status) return <span className="muted">-</span>;
  return <span className={`badge tone-${toneFor(status)}`}>{label(status)}</span>;
}

/** A step's policy decision, read against where the step is now (see `policyBadge`). */
export function PolicyBadge({ outcome, stepStatus }: { outcome: string | null; stepStatus: string }) {
  const badge = policyBadge(outcome, stepStatus);
  if (!badge) return <span className="muted">-</span>;
  return <span className={`badge tone-${badge.tone}`}>{badge.text}</span>;
}
