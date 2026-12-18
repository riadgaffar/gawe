import type { StepView } from "@/lib/api-types";
import { ASKING_AGAIN, voidLines } from "@/lib/cancel-view";
import { relativeTime } from "@/lib/format";
import { NOBODY, type People } from "@/lib/people";
import { namesFrom } from "@/lib/person-label";

/** M39: a step's voided approvals, oldest first, each with why it no longer counts, and whether
 * the step is asking again. Everyone who can open the run sees it. */
export function StepVoids({ step, people = NOBODY }: { step: StepView; people?: People }) {
  const lines = voidLines(step, namesFrom(people).line);
  if (lines.length === 0 && !step.asking_again) return null;
  return (
    <div data-testid="step-voids">
      {lines.map((line) => (
        <div className="muted" key={line.voidedAt}>
          {line.text}{" "}
          <time dateTime={line.voidedAt} title={line.voidedAt}>{relativeTime(line.voidedAt)}</time>
        </div>
      ))}
      {step.asking_again && <div className="notice wait">{ASKING_AGAIN}</div>}
    </div>
  );
}
