// Mirrors src/gawe/api/schemas.py. Keep in sync with docs/api.md.

export type VerificationView = {
  record_evidence?: RecordEvidenceView | null;
  job_id: string;
  step_id: string;
  plan_version: number;
  operation_key: string;
  action_hash: string;
  generation?: number;
  deadline: string;
  due_at: string;
  outcome: string | null;
  code: string | null;
  protocol_error: string | null;
  evidence: Record<string, unknown>;
};

export type CheckView = {
  rule_id: string;
  path: string;
  op: string;
  unreadable: boolean;
};

export type StepView = {
  record_evidence?: RecordEvidenceView | null;
  verification?: VerificationView | null;
  step_id: string;
  tool: string;
  status: string;
  depends_on: string[];
  policy_outcome: string | null;
  policy_rule_ids: string[];
  policy_checks: CheckView[];
  approver_role: string | null;
  action_hash: string | null;
  error: string | null;
  handoff?: HandoffMarkView | null;
  // M22: conditions read just before sending, which the target can't enforce.
  checked_not_enforced?: string[];
  // M34: the decision that counts now on this step's approval.
  decision?: DecisionView | null;
  // M39: approvals voided on this step, oldest first, and whether it is asking again.
  voided_approvals?: VoidedApprovalView[];
  asking_again?: boolean;
};

// M39: an approval that no longer authorizes its step, and why.
export type VoidedApprovalView = {
  decided_by: string;
  decided_at: string;
  voided_at: string;
  reason: "approver_lost" | "ambiguous_order";
};

// M39: a cancel's outcome and each step's state.
export type CancelStepState =
  | "confirmed"
  | "disputed"
  | "uncertain"
  | "running"
  | "completed_read"
  | "failed_read"
  | "not_sent"
  | "stopped";

export type CancelView = {
  outcome: "cancelled" | "pending" | "already_finished";
  steps: { step_id: string; state: CancelStepState }[];
};

// M34: who decided a step's approval, when and why. A person's reason is `comment`; a closure by
// GAWE (`decided_by` "gawe.system") has a code in `closed_because` and never a comment.
export type DecisionView = {
  outcome: "approved" | "rejected";
  decided_by: string;
  decided_at: string;
  comment: string | null;
  closed_because: string | null;
};

// A prepare-only step (M20): the role that may mark it, and what the person said.
export type HandoffMarkView = {
  role: string;
  marked_by: string | null;
  marked_at: string | null;
  reference: string | null;
};

export type ProfileInputs = Record<string, "source" | "upload">;

export type DocumentRefView = {
  system: string;
  document_id: string;
  version_id: string;
  sha256: string;
  byte_size: number;
  file_type: string;
  pages: number | null;
  hidden_chars: number;
  hidden_exact: boolean;
  tracked_changes: boolean;
};

export type RunView = {
  run_id: string;
  objective: string;
  profile: string;
  source_id: string | null;
  source_version?: DocumentRefView | null;
  // M29: set only for a run under the scripted demo model.
  model_mode?: "honest" | "fooled" | null;
  status: string;
  error: string | null;
  acting_user_id: string;
  plan_version: number;
  created_at: string;
  completed_at: string | null;
  steps: StepView[];
  // M39: set once a cancel is registered.
  cancel?: CancelView | null;
};

export type ApprovalView = {
  record_evidence?: RecordEvidenceView | null;
  model_mode?: "honest" | "fooled" | null;
  // What preparation added for the approver; a settings change (M30) puts was/now and the dry
  // run under `settings_change`.
  preparation?: Record<string, unknown>;
  approval_id: string;
  run_id: string;
  step_id: string;
  tool: string;
  risk_tier: string;
  resolved_args: Record<string, unknown>;
  action_hash: string;
  approver_role: string;
  reason: string;
  requested_by: string;
  requested_at: string;
  expires_at: string;
  decision: string | null;
  decided_by: string | null;
  comment?: string | null; // M34: the approver's reason, once decided
  typed_fields: TypedFieldView[];
  free_text_fields: FreeTextFieldView[];
  difference: DifferenceView;
  history: HistoryItemView[];
};

// A prepare-only action waiting for a person to carry it out by hand (M20).
export type HandoffView = {
  run_id: string;
  step_id: string;
  tool: string;
  risk_tier: string;
  resolved_args: Record<string, unknown>;
  preparation: Record<string, unknown>;
  action_hash: string;
  role: string;
  policy_outcome: string | null;
  reason: string;
  requested_by: string;
  status: string;
  marked_by: string | null;
  marked_at: string | null;
  reference: string | null;
  typed_fields: TypedFieldView[];
  free_text_fields: FreeTextFieldView[];
};

export type HandoffInput = {
  outcome: "done" | "not_done";
  action_hash: string;
  reference?: string;
};

export type TypedFieldView = {
  path: string;
  value: unknown;
};

// Model-written text: show path, label and length; render content only on explicit expand.
export type FreeTextFieldView = {
  path: string;
  label: string;
  length: number;
  content: unknown;
};

export type ChangeView = {
  path: string;
  kind: "typed" | "free_text";
  change: "added" | "removed" | "changed" | "unchanged";
  before?: unknown;
  after?: unknown;
};

// An earlier action on the same subject that a rule counted (M24): typed values only.
export type HistoryItemView = {
  tool: string;
  run_id: string;
  step_id: string;
  run_started_at: string;
  values: Record<string, unknown>;
};

export type DifferenceView = {
  previous_approval_id: string | null;
  previous_decided_at: string | null;
  changes: ChangeView[];
};

export type AuditEventView = {
  seq: number;
  type: string;
  actor: string;
  payload_hash: string;
  hash: string;
  ts: string;
};

export type AnchorView = {
  status: "none" | "matched" | "mismatch" | "evidence_invalid" | "unavailable";
  source: "stored" | "caller" | null;
  sink: string | null;
  external: boolean;
  seq: number | null;
  anchored_at: string | null;
  timestamped_at: string | null;
  events_after_anchor: number;
};

export type AuditVerificationView = {
  ok: boolean;
  checked: number;
  head: string | null;
  failed_seq: number | null;
  reason: string | null;
  anchor?: AnchorView | null;
};

export type MeView = {
  user_id: string;
  tenant_id: string;
  roles: string[];
  // M36: for display, when known; older APIs leave them out.
  name?: string | null;
  email?: string | null;
};

// M36: who a user id is, for display. The current name and the address the person was invited
// with (it may be stale); the user id is what the record keeps.
export type PersonView = {
  user_id: string;
  kind: "person" | "service";
  name: string | null;
  email: string | null;
};

// IT access names a ticket (`source_id`) instead of sending a document; the server reads it.
export type StartRunInput = {
  objective: string;
  profile: string;
  document?: string;
  source_id?: string;
  model_mode?: "honest" | "fooled";
};

// M29: what GET /v1/demo tells the UI. Names, roles and scenes; never a token.
export type DemoPerson = { key: string; name: string; title: string; roles: string[] };
export type DemoCompany = {
  key: string;
  name: string;
  tenant_id: string;
  summary: string;
  people: DemoPerson[];
};
export type DemoScene = {
  scene_id: string;
  title: string;
  objective: string;
  document: string;
  modes: ("honest" | "fooled")[];
  fooled_how: string | null;
  expect: string;
};
export type DemoInfo = {
  model: string;
  companies: DemoCompany[];
  scenes: DemoScene[];
  fixture: { company: string; run_id: string } | null;
};

// A next-day review finding or sample: ids and a reason, never argument values.
export type ReviewItemView = {
  item_id: string;
  day: string;
  run_id: string;
  step_id: string | null;
  action_hash: string | null;
  reason: string;
  key_id: string | null;
  status: "open" | "confirmed" | "missed_risk";
  created_at: string;
  decided_by: string | null;
  decided_at: string | null;
};

export type Verdict = "confirmed" | "missed_risk";

export type DecisionInput = {
  decision: "approved" | "rejected";
  action_hash: string;
  comment?: string;
};


// GET /v1/runs/{run}/steps/{step}/undo. The record is captured state, not a live CRM read.
export type UndoRecordView = {
  undo_id: string;
  run_id: string;
  step_id: string;
  action_hash: string;
  state: "pending" | "armed" | "unavailable" | "requested" | "used" | "failed";
  prior: { risk_level: string; summary: string } | null;
  result_version: string | null;
  reason: string | null;
};
export type UndoView = {
  record: UndoRecordView | null;
  later_steps: { step_id: string; tool: string; outcome: string }[];
  notice: string;
};

export type CapturedField = { path: string; present: boolean; value: string | number | boolean | null };
export type RecordSnapshot = {
  resource: string; subject: string; revision: string; captured_at: string;
  basis: "preparation" | "confirmed_original"; source_action_hash: string | null;
  fields: CapturedField[];
};
export type RecordObservation = {
  resource: string; subject: string; revision: string | null; observed_at: string;
  timing: "at_guard" | "after_refusal"; status: "observed" | "missing" | "unavailable";
  reason: "unreadable" | "not_recorded" | "invalid" | null; fields: CapturedField[];
};
export type RecordTargetView = {
  resource: string; subject: string; guard_revision: string;
  state: "captured" | "changed" | "unchanged" | "no_fields_tracked" | "snapshot_unavailable" | "observation_unavailable" | "record_missing";
  snapshot: RecordSnapshot | null; observation: RecordObservation | null;
  rows: { before: CapturedField; observed: CapturedField; changed: boolean }[];
};
// M37: the file a run read against the one its contract pointed at after a refusal.
export type DocumentChangeView = {
  state: "changed" | "unchanged" | "unavailable";
  run_document_id: string; run_version_id: string;
  current_document_id: string | null; current_version_id: string | null;
  reason: string | null; observed_at: string;
};
export type RecordEvidenceView = {
  action_hash: string; code: "record_changed" | "event_changed" | null;
  coverage: "complete" | "partial" | "unavailable"; records: RecordTargetView[];
  document?: DocumentChangeView | null;
};

// M30: a tenant's app settings, their versions, and a proposal with its dry run.
export type SettingsVersionView = {
  app: string;
  version: number;
  state: "proposed" | "active" | "rejected" | "superseded" | "retired";
  settings: Record<string, unknown>;
  settings_sha256: string;
  base_version: number | null;
  proposed_by: string | null;
  decided_by: string | null;
  run_id: string | null;
  created_at: string;
  decided_at: string | null;
};

export type SettingsView = {
  app: string;
  schema: SettingsSchema;
  active: SettingsVersionView;
  versions: SettingsVersionView[];
};

export type SettingsSchema = {
  type?: string;
  properties?: Record<string, SchemaNode>;
  required?: string[];
  additionalProperties?: boolean;
};

export type SchemaNode = {
  type?: string | string[];
  enum?: unknown[];
  items?: SchemaNode;
  minimum?: number;
  uniqueItems?: boolean;
  minLength?: number;
};

export type DryRunOutcome = { outcome: string; rule_ids: string[]; approver_role: string | null };

export type DryRunView = {
  window_days: number;
  cap: number;
  considered: number;
  skipped: number;
  changed: number;
  changes: Record<string, number>;
  steps: { run_id: string; step_id: string; tool: string; before: DryRunOutcome; after: DryRunOutcome }[];
  in_progress: { run_id: string; status: string; settings_version: number | null }[];
  note: string;
};

export type ProposalView = {
  proposal: SettingsVersionView;
  dry_run: DryRunView | null;
  run_id: string | null;
  run_status: string | null;
};

export type SettingsChange = {
  app: string;
  version: number;
  base_version: number;
  was: Record<string, unknown>;
  now: Record<string, unknown>;
  dry_run: DryRunView | null;
};

// M33: the tenant's people, their changes, and a proposal's preview (OIDC mode only).
export type PersonStatus = "invited" | "active" | "disabled";

export type MemberView = {
  user_id: string;
  email: string | null;
  name: string | null;
  status: PersonStatus;
  linked: boolean; // has signed in with a provider
  roles: string[];
  revision: number;
};

export type PeopleChangeKind = "invite" | "roles" | "disable" | "enable";

export type PeopleChangeView = {
  change_id: string;
  kind: PeopleChangeKind;
  subject: string | null; // null until a new invite applies
  email: string | null;
  name: string | null;
  roles_added: string[];
  roles_removed: string[];
  needs_approval: boolean;
  base_revision: number | null;
  proposed_by: string | null;
  source: "api" | "operator";
  run_id: string | null;
  approval_id: string | null;
  state: "proposed" | "applied" | "rejected" | "expired" | "cancelled" | "superseded" | "refused";
  code: string | null;
  created_at: string;
  settled_at: string | null;
};

export type RoleUseView = {
  role: string;
  approves: { rule_id: string; reason: string }[];
  requires: string[];
  marks_done: string[];
};

export type PeoplePreviewView = {
  roles_before: string[];
  roles_after: string[];
  added_roles: RoleUseView[];
  reads_every_run: boolean;
};

export type PeopleProposalView = {
  change: PeopleChangeView;
  preview: PeoplePreviewView;
  run: RunView | null;
};

export type PeopleChangeInput = {
  kind: PeopleChangeKind;
  user_id?: string;
  email?: string;
  name?: string;
  add?: string[];
  remove?: string[];
};

// What a people approval's preparation carries for the approver (M33), under `people_change`.
export type PeopleChange = {
  change_id: string;
  kind: PeopleChangeKind;
  subject: string | null;
  email: string | null;
  display_name: string | null;
  proposed_by: string | null;
  roles_before: string[];
  roles_after: string[];
  roles_added: string[];
  roles_removed: string[];
};
