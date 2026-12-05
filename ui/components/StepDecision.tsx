import type { DecisionView } from "@/lib/api-types";
import { decisionLine } from "@/lib/decision-view";
import { relativeTime } from "@/lib/format";
import { NOBODY, type People } from "@/lib/people";
import { namesFrom } from "@/lib/person-label";

/** M34: who decided a step, when, and the person's reason as plain text in their own words.
 * Everyone who can open the run sees it. M36: the person by name, with their email or id. */
export function StepDecision({
  decision,
  people = NOBODY,
}: {
  decision: DecisionView | null | undefined;
  people?: People;
}) {
  const line = decisionLine(decision, namesFrom(people));
  if (!line) return null;
  return (
    <div className="muted" data-testid="step-decision">
      {line.text}{" "}
      <time dateTime={line.at} title={line.at}>{relativeTime(line.at)}</time>
      {line.reason !== null && (
        <figure style={{ margin: "0.25rem 0 0" }}>
          <figcaption>{line.reasonBy}&apos;s reason:</figcaption>
          <blockquote style={{ whiteSpace: "pre-wrap", margin: 0 }}>{line.reason}</blockquote>
        </figure>
      )}
    </div>
  );
}
