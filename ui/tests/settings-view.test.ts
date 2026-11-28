import assert from "node:assert/strict";
import { test } from "node:test";
import { approval } from "./render-fixtures.ts";
import { ACTIVE, dryRun, SCHEMA } from "./settings-fixtures.ts";
import {
  canProposeSettings,
  canReadSettings,
  display,
  dryRunModel,
  fieldsFor,
  initialValue,
  problemText,
  readForm,
  settingsChange,
  wasNow,
} from "../lib/settings-view.ts";

test("admins and security approvers read the settings; only admins propose", () => {
  assert.equal(canReadSettings(["admin"]), true);
  assert.equal(canReadSettings(["security_admin"]), true);
  assert.equal(canReadSettings(["case_manager", "legal_reviewer"]), false);
  assert.equal(canProposeSettings(["admin"]), true);
  assert.equal(canProposeSettings(["security_admin"]), false);
});

test("each setting gets a field from its schema", () => {
  assert.deepEqual(
    fieldsFor(SCHEMA).map((f) => [f.name, f.kind]),
    [
      ["internal_domains", "list"],
      ["blocked_domains", "list"],
      ["review_levels_always", "choices"],
      ["large_deal_threshold", "number"],
    ],
  );
  const levels = fieldsFor(SCHEMA)[2];
  assert.ok(levels && levels.kind === "choices");
  assert.deepEqual(levels.choices, ["low", "medium", "high"]);
  assert.equal(fieldsFor({ properties: { odd: { type: "object" } } })[0]?.kind, "json");
});

test("the form starts from the active values and reads back every setting with its type", () => {
  const fields = fieldsFor(SCHEMA);
  const initial = Object.fromEntries(fields.map((f) => [f.name, initialValue(f, ACTIVE[f.name as keyof typeof ACTIVE])]));
  assert.equal(initial.blocked_domains, "competitor.example\nevil.example");
  assert.deepEqual(initial.review_levels_always, ["low"]);
  assert.equal(initial.large_deal_threshold, "100000");
  const form: Record<string, string> = {
    internal_domains: " acme.example \n\nnorthwind.example\nacme.example",
    blocked_domains: "evil.example",
    large_deal_threshold: "250000",
  };
  const read = readForm(fields, (n) => form[n] ?? "", (n) => (n === "review_levels_always" ? ["medium", "low", "bogus"] : []));
  assert.deepEqual(read.errors, []);
  assert.deepEqual(read.values, {
    internal_domains: ["acme.example", "northwind.example"],
    blocked_domains: ["evil.example"],
    review_levels_always: ["low", "medium"],
    large_deal_threshold: 250000,
  });
});

test("a number that isn't one is caught before the API is asked", () => {
  const read = readForm(fieldsFor(SCHEMA), (n) => (n === "large_deal_threshold" ? "lots" : ""), () => []);
  assert.deepEqual(read.errors, ["large deal threshold: enter a number."]);
});

test("the API's field errors read as words and carry no value", () => {
  assert.equal(problemText({ field: "large_deal_threshold", problem: "minimum" }), "large deal threshold is below the smallest value allowed.");
  assert.equal(problemText({ field: "(top level)", problem: "additionalProperties" }), "the settings has a setting the app doesn't know.");
  assert.equal(problemText({ field: "internal_domains.0", problem: "something" }), "internal domains doesn't fit the app's rules.");
});

test("was and now name each setting and mark the changed ones", () => {
  const rows = wasNow({ was: ACTIVE, now: { ...ACTIVE, review_levels_always: [], large_deal_threshold: 250000 } });
  assert.deepEqual(rows.filter((r) => r.changed).map((r) => [r.field, r.was, r.now]), [
    ["large deal threshold", "100,000", "250,000"],
    ["review levels always", "low", "(none)"],
  ]);
  assert.equal(rows.length, 4);
  assert.equal(display(["a", "b"]), "a, b");
});

test("only a settings approval carries a settings change", () => {
  const change = { app: "contract_review", version: 2, base_version: 1, was: ACTIVE, now: ACTIVE, dry_run: null };
  assert.equal(settingsChange(approval({ tool: "gawe.settings.apply", preparation: { settings_change: change } })), change);
  assert.equal(settingsChange(approval({ preparation: { settings_change: change } })), null);
  assert.equal(settingsChange(approval({ tool: "gawe.settings.apply", preparation: {} })), null);
});

test("the dry run reads as counts, changed steps, runs that keep their version and its limit", () => {
  const model = dryRunModel(dryRun());
  assert.equal(model.headline, "1 of 3 recorded decisions from the last 7 days would change.");
  assert.deepEqual(model.counts, [
    '1 from "waits for approval" to "goes through"',
    "1 not checked (a retired tool version, or inputs no longer readable)",
  ]);
  assert.equal(model.steps[0]?.runId, "run/7");
  assert.match(model.steps[0]?.text ?? "", /^crm\.write_assessment, step rate: waits for approval → goes through\. Rules: /);
  assert.deepEqual(model.inProgress, [{ runId: "run/7", text: "paused_for_approval, keeps version 1" }]);
  assert.match(model.note, /can't show a different plan/);
  assert.equal(dryRunModel({ ...dryRun(), changed: 0, changes: {}, steps: [], skipped: 0 }).headline, "No recorded decision from the last 7 days would change (3 checked).");
});
