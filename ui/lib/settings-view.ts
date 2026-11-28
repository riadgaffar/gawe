// The settings page's and the settings approval card's view helpers (M30). Pure, so they run
// under the plain Node test runner. The API checks every proposal; these only shape the form and
// read what the API returned.
import type {
  ApprovalView,
  DryRunView,
  SchemaNode,
  SettingsChange,
  SettingsSchema,
} from "./api-types.ts";

export const SETTINGS_READERS = ["admin", "security_admin"];

export function canReadSettings(roles: string[]): boolean {
  return roles.some((r) => SETTINGS_READERS.includes(r));
}

export function canProposeSettings(roles: string[]): boolean {
  return roles.includes("admin");
}

/** One form field per setting, chosen from its schema. */
export type SettingField =
  | { name: string; kind: "list"; label: string } // strings, one per line
  | { name: string; kind: "choices"; label: string; choices: string[] } // checkboxes
  | { name: string; kind: "number"; label: string; minimum: number | null }
  | { name: string; kind: "json"; label: string }; // anything else, as JSON

function label(name: string): string {
  return name.replace(/_/g, " ");
}

function isType(node: SchemaNode | undefined, type: string): boolean {
  return node?.type === type || (Array.isArray(node?.type) && node.type.includes(type));
}

export function fieldsFor(schema: SettingsSchema): SettingField[] {
  return Object.entries(schema.properties ?? {}).map(([name, node]): SettingField => {
    if (isType(node, "array") && node.items?.enum) {
      return { name, kind: "choices", label: label(name), choices: node.items.enum.map(String) };
    }
    if (isType(node, "array") && isType(node.items, "string")) {
      return { name, kind: "list", label: label(name) };
    }
    if (isType(node, "number") || isType(node, "integer")) {
      return { name, kind: "number", label: label(name), minimum: node.minimum ?? null };
    }
    return { name, kind: "json", label: label(name) };
  });
}

/** What a field shows before the admin changes anything: the active value. */
export function initialValue(field: SettingField, value: unknown): string | string[] {
  if (field.kind === "list") return Array.isArray(value) ? value.map(String).join("\n") : "";
  if (field.kind === "choices") return Array.isArray(value) ? value.map(String) : [];
  if (field.kind === "number") return typeof value === "number" ? String(value) : "";
  return JSON.stringify(value ?? null);
}

export type FormRead = { values: Record<string, unknown>; errors: string[] };

/** The proposal's values from the form: every setting, as the schema's types. Blank lines and
 * repeats in a list are dropped. The API checks the result against the schema. */
export function readForm(
  fields: SettingField[],
  get: (name: string) => string,
  getAll: (name: string) => string[],
): FormRead {
  const values: Record<string, unknown> = {};
  const errors: string[] = [];
  for (const field of fields) {
    if (field.kind === "list") {
      const lines = get(field.name).split("\n").map((l) => l.trim()).filter(Boolean);
      values[field.name] = [...new Set(lines)];
    } else if (field.kind === "choices") {
      values[field.name] = field.choices.filter((c) => getAll(field.name).includes(c));
    } else if (field.kind === "number") {
      const raw = get(field.name).trim();
      const number = raw === "" ? NaN : Number(raw);
      if (!Number.isFinite(number)) errors.push(`${field.label}: enter a number.`);
      else values[field.name] = number;
    } else {
      try {
        values[field.name] = JSON.parse(get(field.name));
      } catch {
        errors.push(`${field.label}: not valid JSON.`);
      }
    }
  }
  return { values, errors };
}

const PROBLEMS: Record<string, string> = {
  minimum: "is below the smallest value allowed",
  type: "is the wrong kind of value",
  enum: "is not one of the choices",
  uniqueItems: "lists something twice",
  minLength: "has an empty entry",
  required: "is missing",
  additionalProperties: "has a setting the app doesn't know",
};

/** The API's field errors in words. It names the field and the kind of problem, never the
 * value. */
export function problemText(detail: { field?: string; problem?: string }): string {
  const name = detail.field && detail.field !== "(top level)" ? detail.field.split(".")[0] : "";
  const field = name ? label(name) : "the settings";
  return `${field} ${PROBLEMS[detail.problem ?? ""] ?? "doesn't fit the app's rules"}.`;
}

/** A value as the page shows it. */
export function display(value: unknown): string {
  if (Array.isArray(value)) return value.length ? value.map(String).join(", ") : "(none)";
  if (typeof value === "number") return value.toLocaleString("en-US");
  if (value === null || value === undefined) return "(not set)";
  return typeof value === "string" ? value : JSON.stringify(value);
}

export type WasNowRow = { field: string; was: string; now: string; changed: boolean };

export function wasNow(change: Pick<SettingsChange, "was" | "now">): WasNowRow[] {
  const names = [...new Set([...Object.keys(change.was), ...Object.keys(change.now)])].sort();
  return names.map((name) => {
    const was = display(change.was[name]);
    const now = display(change.now[name]);
    return { field: label(name), was, now, changed: JSON.stringify(change.was[name]) !== JSON.stringify(change.now[name]) };
  });
}

/** The settings change a settings approval carries, or null for any other approval. */
export function settingsChange(approval: ApprovalView): SettingsChange | null {
  if (approval.tool !== "gawe.settings.apply") return null;
  const found = approval.preparation?.settings_change;
  if (!found || typeof found !== "object") return null;
  const change = found as SettingsChange;
  return change.was && change.now ? change : null;
}

const OUTCOMES: Record<string, string> = {
  allow: "goes through",
  needs_approval: "waits for approval",
  deny: "is denied",
};

export function outcomeText(outcome: string): string {
  return OUTCOMES[outcome] ?? outcome;
}

export type DryRunModel = {
  headline: string;
  counts: string[];
  steps: { key: string; runId: string; text: string }[];
  inProgress: { runId: string; text: string }[];
  more: number;
  note: string;
};

export function dryRunModel(dry: DryRunView): DryRunModel {
  const headline =
    dry.changed === 0
      ? `No recorded decision from the last ${dry.window_days} days would change (${dry.considered} checked).`
      : `${dry.changed} of ${dry.considered} recorded decisions from the last ${dry.window_days} days would change.`;
  const counts = Object.entries(dry.changes).map(([key, n]) => {
    const [before = "", after = ""] = key.split("->");
    return `${n} from "${outcomeText(before)}" to "${outcomeText(after)}"`;
  });
  if (dry.skipped) counts.push(`${dry.skipped} not checked (a retired tool version, or inputs no longer readable)`);
  const steps = dry.steps.map((s) => {
    const role = s.after.approver_role ? ` (${s.after.approver_role})` : "";
    const rules = s.before.rule_ids.join(", ") + " → " + s.after.rule_ids.join(", ");
    return {
      key: `${s.run_id}/${s.step_id}`,
      runId: s.run_id,
      text: `${s.tool}, step ${s.step_id}: ${outcomeText(s.before.outcome)} → ${outcomeText(s.after.outcome)}${role}. Rules: ${rules}`,
    };
  });
  const inProgress = dry.in_progress.map((r) => ({
    runId: r.run_id,
    text: `${r.status}, keeps version ${r.settings_version ?? "active at its start"}`,
  }));
  return { headline, counts, steps, inProgress, more: Math.max(0, dry.changed - steps.length), note: dry.note };
}
