// M36: looking up the people a page mentions (plain helpers for the Node test runner).
//
// The page collects the ids it shows, asks the API in batches of 100 (sent at the same time), and
// labels each id with lib/person-label.ts. A failed batch leaves its ids unlabelled; it never
// breaks the page.
import type { PersonView } from "./api-types.ts";

export const MAX_LOOKUP = 100;

/** What a page knows about the ids it shows, keyed by user id. */
export type People = ReadonlyMap<string, PersonView>;
export const NOBODY: People = new Map();

/** GAWE's own actors (`gawe.system`, `gawe.executor`, …) are never people to look up. */
export function isSystemActor(id: string): boolean {
  return id.startsWith("gawe.");
}

/** The ids worth asking about: each once, in first-seen order, without blanks or GAWE's own. */
export function idsToLookUp(ids: Iterable<string | null | undefined>): string[] {
  const seen = new Set<string>();
  for (const id of ids) {
    if (id && !isSystemActor(id)) seen.add(id);
  }
  return [...seen];
}

export function batches<T>(items: readonly T[], size = MAX_LOOKUP): T[][] {
  const out: T[][] = [];
  for (let i = 0; i < items.length; i += size) out.push(items.slice(i, i + size));
  return out;
}

/** Looks up every id through `lookup` (one API call a batch). Never throws. */
export async function lookUpPeople(
  lookup: (ids: string[]) => Promise<PersonView[]>,
  ids: Iterable<string | null | undefined>,
): Promise<People> {
  const wanted = idsToLookUp(ids);
  if (wanted.length === 0) return NOBODY;
  const results = await Promise.allSettled(
    batches(wanted).map(async (batch) => lookup(batch)),
  );
  const people = new Map<string, PersonView>();
  for (const result of results) {
    if (result.status !== "fulfilled" || !Array.isArray(result.value)) continue;
    for (const person of result.value) people.set(person.user_id, person);
  }
  return people;
}
