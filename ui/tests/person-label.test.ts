// M36 D5: how the UI shows a user id, one test per row of the design's table, in both places.
import assert from "node:assert/strict";
import { test } from "node:test";
import type { PersonView } from "../lib/api-types.ts";
import { personLabel, shortLabel } from "../lib/person-label.ts";

const p = (user_id: string, over: Partial<PersonView> = {}): PersonView => ({
  user_id, kind: "person", name: null, email: null, ...over,
});
const people = new Map<string, PersonView>([
  ["u-ann", p("u-ann", { name: "Ann Example", email: "ann@example.test" })],
  ["u-ben", p("u-ben", { name: "Ben Example" })],
  ["u-cy", p("u-cy", { email: "cy@example.test" })],
  ["u-dee", p("u-dee")],
  ["u-bot", p("u-bot", { kind: "service", name: "Nightly bot" })],
  ["u-anon", p("u-anon", { kind: "service" })],
]);
const both = (id: string) => [personLabel(id, people, "line"), personLabel(id, people, "table")];

test("a person with a name and email: name and email on a line, the name in a table", () => {
  assert.deepEqual(both("u-ann"), [
    { text: "Ann Example · ann@example.test", title: "ann@example.test · u-ann" },
    { text: "Ann Example", title: "ann@example.test · u-ann" },
  ]);
});

test("a person with a name and no email: the user id stands beside the name on a line", () => {
  assert.deepEqual(both("u-ben"), [
    { text: "Ben Example · u-ben", title: "u-ben" },
    { text: "Ben Example", title: "u-ben" },
  ]);
});

test("a person with an email and no name shows the email", () => {
  assert.deepEqual(both("u-cy"), [
    { text: "cy@example.test", title: "u-cy" },
    { text: "cy@example.test", title: "u-cy" },
  ]);
});

test("a person with neither shows the id", () => {
  assert.deepEqual(both("u-dee").map((l) => l.text), ["u-dee", "u-dee"]);
});

test("a service is marked as a script, by name or by id", () => {
  assert.deepEqual(both("u-bot").map((l) => l.text), ["Nightly bot (script)", "Nightly bot (script)"]);
  assert.deepEqual(both("u-anon").map((l) => l.text), ["u-anon (script)", "u-anon (script)"]);
});

test("GAWE's closures read as GAWE, and its other actors as themselves", () => {
  assert.deepEqual(both("gawe.system").map((l) => l.text), ["GAWE", "GAWE"]);
  const lookalike = new Map([["gawe.executor", p("gawe.executor", { name: "Mallory" })]]);
  assert.equal(personLabel("gawe.executor", lookalike, "line").text, "gawe.executor");
});

test("an id nobody returned shows as itself", () => {
  assert.deepEqual(both("u-nobody"), [
    { text: "u-nobody", title: "u-nobody" },
    { text: "u-nobody", title: "u-nobody" },
  ]);
});

test("a person who calls themself GAWE still shows their email on a line", () => {
  const spoof = new Map([["u-eve", p("u-eve", { name: "GAWE", email: "eve@example.test" })]]);
  assert.equal(personLabel("u-eve", spoof, "line").text, "GAWE · eve@example.test");
});

test("the short label is the table's", () => {
  assert.equal(shortLabel("u-ann", people), "Ann Example");
  assert.equal(shortLabel("u-nobody", people), "u-nobody");
});
