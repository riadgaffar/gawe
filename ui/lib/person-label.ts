// M36: how the UI shows a user id (plain helpers for the Node test runner).
//
// Names are display only, and current: not the name when the person acted. The email is the one
// they were invited with, and may be stale. The user id is what the record keeps.
//
// A line that records a decision or a request ("Rejected by …", "Requested by …", "proposed by …")
// always shows something the person can't choose (the email, or the user id) beside the name, so a
// misleading name can be seen through. Tables and the header show the name, with the email and the
// id in the title.
import { SYSTEM_ACTOR, type Names } from "./decision-view.ts";
import type { People } from "./people.ts";
import { isSystemActor } from "./people.ts";

export type Place = "line" | "table";
export type PersonLabel = { text: string; title: string };

const SEP = " · ";

export function personLabel(id: string, people: People, place: Place): PersonLabel {
  if (id === SYSTEM_ACTOR) return { text: "GAWE", title: id };
  const person = isSystemActor(id) ? undefined : people.get(id);
  if (!person) return { text: id, title: id };
  const title = [person.email, id].filter(Boolean).join(SEP);
  if (person.kind === "service") {
    return { text: `${person.name ?? id} (script)`, title: id };
  }
  if (person.name) {
    if (place === "table") return { text: person.name, title };
    return { text: `${person.name}${SEP}${person.email ?? id}`, title };
  }
  if (person.email) return { text: person.email, title: id };
  return { text: id, title: id };
}

/** The shortest label: a name, an email or the id. For "<who>'s reason" after a full line. */
export function shortLabel(id: string, people: People): string {
  return personLabel(id, people, "table").text;
}

/** The names a decision line uses (lib/decision-view.ts), from what the page looked up. */
export function namesFrom(people: People): Names {
  return {
    line: (id) => personLabel(id, people, "line").text,
    short: (id) => shortLabel(id, people),
  };
}
