// The start-run form's synthetic samples (plain helpers, so they run under the Node test runner).

/** A sample from `public/samples/index.json`. One with a `ticket` is read from the mock ticket
 * system by id, not uploaded. */
export type Sample = { file: string; profile: string; objective: string; title: string; ticket?: string; source_id?: string };

/** The samples a run can be started with here: those whose profile the API serves
 * (`GET /v1/profiles`). `null` means the API didn't say, so every sample is offered. */
export function servedSamples(samples: Sample[], profiles: string[] | null): Sample[] {
  if (profiles === null) return samples;
  const served = new Set(profiles);
  return samples.filter((s) => served.has(s.profile));
}

/** The profile the form starts with: contract_review if served, else the first one served. */
export function startingProfile(profiles: string[] | null): string {
  if (profiles === null || profiles.includes("contract_review")) return "contract_review";
  return profiles[0] ?? "";
}
