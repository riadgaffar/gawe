import type { People } from "@/lib/people";
import { personLabel, type Place } from "@/lib/person-label";

/** M36: a user id shown as the person (lib/person-label.ts). With `showId`, the id itself is shown
 * too, as visible text, where attribution is what the page is for (the audit trail). */
export function Person({
  id,
  people,
  place,
  showId = false,
}: {
  id: string;
  people: People;
  place: Place;
  showId?: boolean;
}) {
  const label = personLabel(id, people, place);
  return (
    <>
      <span title={label.title}>{label.text}</span>
      {showId && label.text !== id && (
        <>
          <br />
          <code className="muted">{id}</code>
        </>
      )}
    </>
  );
}
