import assert from "node:assert/strict";
import { test } from "node:test";
import { type Sample, servedSamples, startingProfile } from "../lib/samples.ts";

const contract: Sample = { file: "C-1001.md", profile: "contract_review", objective: "o", title: "C-1001" };
const ticket: Sample = { file: "T-1.md", profile: "it_access", objective: "o", title: "T-1", ticket: "T-1" };

test("only samples for profiles the API serves are offered", () => {
  assert.deepEqual(servedSamples([contract, ticket], ["it_access"]), [ticket]);
  assert.deepEqual(servedSamples([contract, ticket], ["contract_review"]), [contract]);
  assert.deepEqual(servedSamples([contract, ticket], []), []);
});

test("when the API doesn't say, every sample is offered", () => {
  assert.deepEqual(servedSamples([contract, ticket], null), [contract, ticket]);
});

test("the form starts on a profile the API serves", () => {
  assert.equal(startingProfile(["contract_review", "it_access"]), "contract_review");
  assert.equal(startingProfile(["it_access"]), "it_access");
  assert.equal(startingProfile(null), "contract_review");
  assert.equal(startingProfile([]), "");
});
