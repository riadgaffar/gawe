// M30: a settings view, a dry run and a settings approval, as the API returns them.
import type { DryRunView, SettingsView } from "../lib/api-types.ts";

export const SCHEMA = {
  type: "object",
  properties: {
    internal_domains: { type: "array", items: { type: "string", minLength: 1 }, uniqueItems: true },
    blocked_domains: { type: "array", items: { type: "string", minLength: 1 }, uniqueItems: true },
    review_levels_always: { type: "array", items: { enum: ["low", "medium", "high"] }, uniqueItems: true },
    large_deal_threshold: { type: "number", minimum: 0 },
  },
  required: ["internal_domains", "blocked_domains", "review_levels_always", "large_deal_threshold"],
  additionalProperties: false,
};

export const ACTIVE = {
  internal_domains: ["acme.example"],
  blocked_domains: ["competitor.example", "evil.example"],
  review_levels_always: ["low"],
  large_deal_threshold: 100000,
};

export function settingsView(): SettingsView {
  const base = {
    app: "contract_review",
    settings_sha256: "a".repeat(64),
    decided_at: null,
    created_at: "2026-11-27T12:00:00Z",
  };
  return {
    app: "contract_review",
    schema: SCHEMA,
    active: { ...base, version: 1, state: "active", settings: ACTIVE, base_version: null, proposed_by: null, decided_by: null, run_id: null },
    versions: [
      { ...base, version: 2, state: "proposed", settings: { ...ACTIVE, review_levels_always: [] }, base_version: 1, proposed_by: "dana", decided_by: null, run_id: "settings/run" },
      { ...base, version: 1, state: "active", settings: ACTIVE, base_version: null, proposed_by: null, decided_by: null, run_id: null },
    ],
  };
}

export function dryRun(): DryRunView {
  return {
    window_days: 7,
    cap: 500,
    considered: 3,
    skipped: 1,
    changed: 1,
    changes: { "needs_approval->allow": 1 },
    steps: [
      {
        run_id: "run/7",
        step_id: "rate",
        tool: "crm.write_assessment",
        before: { outcome: "needs_approval", rule_ids: ["crm-assessment-allowed", "low-risk-needs-legal"], approver_role: "legal_reviewer" },
        after: { outcome: "allow", rule_ids: ["crm-assessment-allowed"], approver_role: null },
      },
    ],
    in_progress: [{ run_id: "run/7", status: "paused_for_approval", settings_version: 1 }],
    note: "A dry run re-checks recorded decisions with the draft settings. It can't show a different plan.",
  };
}
