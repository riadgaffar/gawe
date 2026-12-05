// M36 D5: collecting a page's ids and looking them up in batches of 100.
import assert from "node:assert/strict";
import { test } from "node:test";
import type { PersonView } from "../lib/api-types.ts";
import { MAX_LOOKUP, batches, idsToLookUp, lookUpPeople } from "../lib/people.ts";

const person = (user_id: string): PersonView => ({
  user_id, kind: "person", name: `Name ${user_id}`, email: null,
});

test("ids are asked about once each, without blanks or GAWE's own actors", () => {
  assert.deepEqual(
    idsToLookUp(["b", "a", null, "b", "", undefined, "gawe.system", "gawe.executor", "a"]),
    ["b", "a"],
  );
});

test("250 ids go as three batches of at most 100", () => {
  const ids = Array.from({ length: 250 }, (_, n) => `u${n}`);
  assert.deepEqual(batches(ids).map((b) => b.length), [100, 100, 50]);
  assert.equal(MAX_LOOKUP, 100);
});

test("every batch is asked at the same time, and the answers are merged", async () => {
  const ids = Array.from({ length: 250 }, (_, n) => `u${n}`);
  const asked: string[][] = [];
  let open = 0;
  let mostOpen = 0;
  const people = await lookUpPeople(async (batch) => {
    asked.push(batch);
    open += 1;
    mostOpen = Math.max(mostOpen, open);
    await new Promise((resolve) => setTimeout(resolve, 5));
    open -= 1;
    return batch.map(person);
  }, [...ids, ...ids]);
  assert.deepEqual(asked.map((b) => b.length), [100, 100, 50]);
  assert.equal(mostOpen, 3);
  assert.equal(people.size, 250);
  assert.equal(people.get("u249")?.name, "Name u249");
});

test("a failed batch leaves only its own ids unlabelled", async () => {
  const ids = Array.from({ length: 150 }, (_, n) => `u${n}`);
  const people = await lookUpPeople(async (batch) => {
    if (batch[0] === "u0") throw new Error("API down");
    return batch.map(person);
  }, ids);
  assert.equal(people.has("u0"), false);
  assert.equal(people.has("u99"), false);
  assert.equal(people.get("u100")?.name, "Name u100");
});

test("no ids, no call; a missing lookup or a strange answer is no names, not an error", async () => {
  let calls = 0;
  const none = await lookUpPeople(async () => { calls += 1; return []; }, ["gawe.system", null]);
  assert.equal(none.size, 0);
  assert.equal(calls, 0);
  const missing = undefined as unknown as (ids: string[]) => Promise<PersonView[]>;
  assert.equal((await lookUpPeople(missing, ["u1"])).size, 0);
  const odd = await lookUpPeople(async () => ({ error: "x" }) as unknown as PersonView[], ["u1"]);
  assert.equal(odd.size, 0);
});
