"""What the API returns. These are views: they never include documents, prompts, signatures,
or anything the Reader saw."""

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from gawe.core.record_changes import FieldChange, RecordObservation, RecordSnapshot


class View(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class MeView(View):
    user_id: str
    tenant_id: str
    roles: tuple[str, ...]
    # M36: for display only, when known: the current name and the address the person was invited
    # with (see PersonView).
    name: str | None = None
    email: str | None = None


class PersonView(View):
    """Who a user id is, for display (M36). The current name, not the name when they acted; the
    email they were invited with, which may be stale; the user id is what the record keeps."""

    user_id: str
    kind: str  # "person" or "service"
    name: str | None
    email: str | None


class RecordTargetView(View):
    resource: str
    subject: str
    guard_revision: str
    state: Literal[
        "captured",
        "changed",
        "unchanged",
        "no_fields_tracked",
        "snapshot_unavailable",
        "observation_unavailable",
        "record_missing",
    ]
    snapshot: RecordSnapshot | None = None
    observation: RecordObservation | None = None
    rows: tuple[FieldChange, ...] = ()


class DocumentChangeView(View):
    """M37: the file the run read against the one its contract pointed at after the refusal."""

    state: Literal["changed", "unchanged", "unavailable"]
    run_document_id: str
    run_version_id: str
    current_document_id: str | None = None
    current_version_id: str | None = None
    reason: str | None = None  # why the current file couldn't be read (a refusal code)
    observed_at: datetime


class RecordEvidenceView(View):
    action_hash: str
    code: Literal["record_changed", "event_changed"] | None = None
    coverage: Literal["complete", "partial", "unavailable"] = "unavailable"
    records: tuple[RecordTargetView, ...] = ()
    document: DocumentChangeView | None = None


class VerificationView(View):
    record_evidence: RecordEvidenceView | None = None
    job_id: str
    step_id: str
    plan_version: int
    operation_key: str
    action_hash: str
    # M39 D5: the authorization generation the intent was written under; a step shows only
    # its current generation's intent, an earlier one's stays in the list.
    generation: int = 0
    deadline: datetime
    due_at: datetime
    outcome: str | None = None
    code: str | None = None
    protocol_error: str | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)


class CheckView(View):
    """One evaluated policy check: never the argument value or the operand."""

    rule_id: str
    path: str
    op: str
    unreadable: bool


class HandoffMarkView(View):
    """Who may mark a prepare-only step, and what the person said (M20)."""

    role: str
    marked_by: str | None = None
    marked_at: datetime | None = None
    reference: str | None = None


class DecisionView(View):
    """Who decided a step's approval, when and why (M34). A person's reason is in `comment`; a
    closure by GAWE (`decided_by` "gawe.system") has its reason code in `closed_because` and never
    a comment. Shown to everyone who can read the run."""

    outcome: Literal["approved", "rejected"]
    decided_by: str
    decided_at: datetime
    comment: str | None = None
    closed_because: str | None = None


class VoidedApprovalView(View):
    """M39 D3: an approval that no longer authorizes its step, and why. `approver_lost`: the
    approver lost the authority it relied on before the step was sent; `ambiguous_order`: two
    requests tied, so neither counts. The step asks again."""

    decided_by: str
    decided_at: datetime
    voided_at: datetime
    reason: Literal["approver_lost", "ambiguous_order"]


class StepView(View):
    record_evidence: RecordEvidenceView | None = None
    step_id: str
    tool: str
    status: str
    depends_on: tuple[str, ...]
    policy_outcome: str | None = None
    policy_rule_ids: tuple[str, ...] = ()
    policy_checks: tuple[CheckView, ...] = ()
    approver_role: str | None = None
    action_hash: str | None = None
    error: str | None = None
    verification: VerificationView | None = None
    handoff: HandoffMarkView | None = None
    # Conditions in other systems this write relies on that its target can't enforce: read just
    # before sending, with a window left between that read and the write (M22).
    checked_not_enforced: tuple[str, ...] = ()
    # M34: the decision that counts now on this step's approval, or None.
    decision: DecisionView | None = None
    # M39 D3/D4: approvals voided on this step, oldest first, and whether it is asking again.
    voided_approvals: tuple[VoidedApprovalView, ...] = ()
    asking_again: bool = False


class DocumentRefView(View):
    """M37: which document version a run read. Ids, a hash, sizes and marks; never text."""

    system: str
    document_id: str
    version_id: str
    sha256: str
    byte_size: int
    file_type: str
    pages: int | None
    hidden_chars: int
    hidden_exact: bool
    tracked_changes: bool


class CancelStepView(View):
    """M39 D7: what a cancel stopped or left for one step (`gawe.core.cancel.step_state`)."""

    step_id: str
    state: Literal[
        "confirmed",
        "disputed",
        "uncertain",
        "running",
        "completed_read",
        "failed_read",
        "not_sent",
        "stopped",
    ]


class CancelView(View):
    """M39 D7: a cancel's outcome and each step's state. The cancel's response is a snapshot;
    the run view carries the same block, updated until every step has a final state."""

    outcome: Literal["cancelled", "pending", "already_finished"]
    steps: tuple[CancelStepView, ...]


class RunView(View):
    run_id: str
    objective: str
    profile: str
    source_id: str | None = None
    # M37: which version of the source's document the run read (ids, hash, marks; no text).
    # Set only for a run started from a source.
    source_version: DocumentRefView | None = None
    # M29: set only for a run under the scripted demo model: "honest" or "fooled".
    model_mode: str | None = None
    # M30: the settings version every decision in the run reads (none for a run before M30).
    settings_version: int | None = None
    status: str
    error: str | None
    acting_user_id: str
    plan_version: int
    created_at: datetime
    completed_at: datetime | None
    steps: tuple[StepView, ...]
    # M39 D7: set once a cancel is registered (and on a cancel's own response).
    cancel: CancelView | None = None


class TypedFieldView(View):
    path: str
    value: Any


class FreeTextFieldView(View):
    """Model-written text. Clients show the header (path, label, length) and render `content`
    only after an explicit expand."""

    path: str
    label: str
    length: int
    content: Any


class ChangeView(View):
    """One difference from the last approved call. Free text has no before or after."""

    path: str
    kind: Literal["typed", "free_text"]
    change: Literal["added", "removed", "changed", "unchanged"]
    before: Any = None
    after: Any = None


class DifferenceView(View):
    """Against the most recent approved approval for the same tool in the same tenant."""

    previous_approval_id: str | None = None
    previous_decided_at: datetime | None = None
    changes: tuple[ChangeView, ...] = ()


class HistoryItemView(View):
    """An earlier action on the same subject that a rule counted (M24): typed values only."""

    tool: str
    run_id: str
    step_id: str
    run_started_at: datetime
    values: dict[str, Any] = Field(default_factory=dict)


class ApprovalView(View):
    record_evidence: RecordEvidenceView | None = None
    preparation: dict[str, Any] = Field(default_factory=dict)
    # M29: the run's scripted demo model mode, so the approver sees it was a scripted run.
    model_mode: str | None = None
    approval_id: str
    run_id: str
    step_id: str
    tool: str
    risk_tier: str
    resolved_args: dict[str, Any]
    action_hash: str
    approver_role: str
    reason: str
    requested_by: str
    requested_at: datetime
    expires_at: datetime
    decision: str | None = None
    decided_by: str | None = None
    # M34: the approver's reason, once decided (a system closure's code stays out of it).
    comment: str | None = None
    typed_fields: tuple[TypedFieldView, ...] = ()
    free_text_fields: tuple[FreeTextFieldView, ...] = ()
    difference: DifferenceView = Field(default_factory=DifferenceView)
    history: tuple[HistoryItemView, ...] = ()


class HandoffView(View):
    """A prepare-only action waiting for a person to carry it out by hand (M20). The same
    typed-first layout as an approval; free text is collapsed."""

    run_id: str
    step_id: str
    tool: str
    risk_tier: str
    resolved_args: dict[str, Any]
    preparation: dict[str, Any] = Field(default_factory=dict)
    action_hash: str
    role: str
    policy_outcome: str | None = None
    reason: str
    requested_by: str
    status: str
    marked_by: str | None = None
    marked_at: datetime | None = None
    reference: str | None = None
    typed_fields: tuple[TypedFieldView, ...] = ()
    free_text_fields: tuple[FreeTextFieldView, ...] = ()


class ReviewItemView(View):
    """A next-day review finding or sample. Carries ids and reasons, never argument values."""

    item_id: str
    day: date
    run_id: str
    step_id: str | None
    action_hash: str | None
    reason: str
    key_id: str | None
    status: str
    created_at: datetime
    decided_by: str | None = None
    decided_at: datetime | None = None


class AuditEventView(View):
    seq: int
    type: str
    actor: str
    payload_hash: str
    hash: str
    ts: datetime


class AnchorView(View):
    """How the chain compares with a copy of its head kept outside the database."""

    status: Literal["none", "matched", "mismatch", "evidence_invalid", "unavailable"]
    source: Literal["stored", "caller"] | None = None
    sink: str | None = None
    external: bool = False  # True only when an outside authority vouches for the anchor
    seq: int | None = None
    anchored_at: datetime | None = None
    timestamped_at: datetime | None = None
    events_after_anchor: int = 0


class AuditVerificationView(View):
    ok: bool
    checked: int
    head: str | None
    failed_seq: int | None
    reason: str | None
    anchor: AnchorView | None = None


class ToolView(View):
    name: str
    version: str
    description: str
    side_effect_class: str
    risk_tier: str
    required_roles: tuple[str, ...]
    input_schema: dict[str, Any]


class EventsPage(View):
    events: tuple[AuditEventView, ...]
    run_status: str
    finished: bool


# --- step trace (M23) ------------------------------------------------------------------------
# Hashes, ids, codes and times only, like the audit trail: never argument values, model text or
# read-back evidence.


class TraceDecisionView(View):
    outcome: str
    rule_ids: tuple[str, ...]
    approver_role: str | None = None
    action_hash: str
    signature_valid: bool | None  # None: this service has no key to check it with
    audited: bool  # its `policy.decided` event is in the run's audit trail


class TraceApprovalView(View):
    approval_id: str
    action_hash: str
    current: bool  # bound to the step's current action hash
    approver_role: str
    requested_by: str
    requested_at: datetime
    decision: str | None = None
    decided_by: str | None = None
    decided_at: datetime | None = None
    request_seq: int | None = None  # M39 D3: the step's request order; the latest counts
    voided_at: datetime | None = None  # M39 D3: voided after it was approved, and why
    void_reason: str | None = None
    audited: bool  # its request, (a person's) decision and any voiding are in the audit trail


class TraceAttemptView(View):
    attempt: int
    status: str
    operation_key: str
    action_hash: str | None  # the hash the key was derived from; None when it matches none
    generation: int | None = None  # M39 D5: the authorization generation of the key
    error: str | None = None
    output_hash: str | None = None
    started_at: datetime
    finished_at: datetime | None = None


class TraceConditionView(View):
    result: str  # "held", "changed:<condition>" or "unreadable:<condition>"
    count: int


class TraceReadbackView(View):
    job_id: str
    operation_key: str
    plan_version: int
    action_hash: str
    generation: int = 0  # M39 D5: the authorization generation it was sent under
    current: bool
    superseded: bool = False  # an earlier generation's intent, replaced by asking again
    outcome: str | None = None
    code: str | None = None


class StepTraceView(View):
    """One step's records joined by the hash or key that links them, and the links that fail."""

    run_id: str
    step_id: str
    plan_version: int
    tool: str
    tool_version: str
    status: str
    error: str | None = None
    args_hash: str | None  # hash of the resolved arguments, never the arguments
    action_hash: str | None
    superseded_hashes: tuple[str, ...] = ()  # earlier hashes a recipient change replaced
    generation: int = 0  # M39 D5: how many times its authorization was invalidated
    decision: TraceDecisionView | None = None
    approvals: tuple[TraceApprovalView, ...] = ()
    attempts: tuple[TraceAttemptView, ...] = ()
    conditions: tuple[TraceConditionView, ...] = ()
    handoff: HandoffMarkView | None = None
    readback: tuple[TraceReadbackView, ...] = ()
    gaps: tuple[str, ...] = ()


class SettingsVersionView(View):
    """One version of a tenant's app settings (M30)."""

    app: str
    version: int
    state: str
    settings: dict[str, Any]
    settings_sha256: str
    base_version: int | None = None
    proposed_by: str | None = None
    decided_by: str | None = None
    run_id: str | None = None
    created_at: datetime
    decided_at: datetime | None = None


class SettingsView(View):
    """An app's settings for the caller's tenant: the schema a proposal must fit, the active
    version, and every version, newest first."""

    app: str
    schema_: dict[str, Any] = Field(alias="schema")
    active: SettingsVersionView
    versions: tuple[SettingsVersionView, ...]


class ProposalView(View):
    """A proposed version with its saved dry run and the run that applies it."""

    proposal: SettingsVersionView
    dry_run: dict[str, Any] | None = None
    run_id: str | None = None
    run_status: str | None = None


class MemberView(View):
    """A person in the tenant, for those who manage people (M33 D8). Services aren't listed."""

    user_id: str
    email: str | None
    name: str | None
    status: str  # invited | active | disabled
    linked: bool  # has signed in with a provider
    roles: tuple[str, ...]
    revision: int


class PeopleChangeView(View):
    """One recorded change to a person (M33 D7)."""

    change_id: str
    kind: str
    subject: str | None  # null until a new invite is applied
    email: str | None
    name: str | None
    roles_added: tuple[str, ...]
    roles_removed: tuple[str, ...]
    needs_approval: bool
    base_revision: int | None
    proposed_by: str | None
    source: str  # api | operator
    run_id: str | None
    approval_id: str | None
    state: str
    code: str | None
    created_at: datetime
    settled_at: datetime | None


class RoleUseView(View):
    """What a role lets its holder do, by the rules and tools loaded now."""

    role: str
    approves: tuple[dict[str, str], ...] = ()  # {"rule_id", "reason"}
    requires: tuple[str, ...] = ()  # tools that need the role
    marks_done: tuple[str, ...] = ()  # prepare-only tools the role marks done


class PeoplePreviewView(View):
    roles_before: tuple[str, ...]
    roles_after: tuple[str, ...]
    added_roles: tuple[RoleUseView, ...]
    reads_every_run: bool


class PeopleProposalView(View):
    """The answer to a proposal: the change, its preview and, if it waits for approval, its
    run."""

    change: PeopleChangeView
    preview: PeoplePreviewView
    run: RunView | None = None
