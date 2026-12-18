"""Everything the API does, with no web framework in sight.

Every method takes the caller's `Identity` and enforces, in this order: the tenant boundary
(another tenant's run or approval is reported as not found), then the caller's role or ownership.
The routes only translate HTTP to these calls, so the rules are tested here once.

Who may do what:
* start a run, list/view runs, view a run's audit trail or a step's trace: any authenticated
  user in the tenant;
* cancel or resume a run: the user who started it, or anyone with the `admin` role;
* see an approval in the inbox: someone holding the approver role the policy named, who did not
  request it themselves;
* list next-day review items and give a verdict: the `legal_reviewer` role, and never on a run
  the reviewer started;
* decide an approval: the approval service's rules (hash match, expiry, separation of duties,
  role); this layer only adds the tenant check and maps failures to API errors;
* see and mark a hand-off (a prepare-only step waiting for a person): someone holding the role
  the setting names, who did not start the run; the orchestrator enforces it again on marking.
"""

import contextlib
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from gawe.api import trace as step_trace
from gawe.api.auth import Identity
from gawe.api.background import Background
from gawe.api.errors import (
    ApiError,
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    PeopleRefusedError,
    PeopleUnavailableError,
    RunFinishedConflict,
    TooManyRequestsError,
)
from gawe.api.record_evidence import RecordPresenter
from gawe.api.schemas import (
    AnchorView,
    ApprovalView,
    AuditEventView,
    AuditVerificationView,
    CancelStepView,
    CancelView,
    ChangeView,
    CheckView,
    DecisionView,
    DifferenceView,
    DocumentRefView,
    EventsPage,
    FreeTextFieldView,
    HandoffMarkView,
    HandoffView,
    HistoryItemView,
    MemberView,
    PeopleChangeView,
    PeoplePreviewView,
    PeopleProposalView,
    ProposalView,
    ReviewItemView,
    RoleUseView,
    RunView,
    SettingsVersionView,
    SettingsView,
    StepTraceView,
    StepView,
    ToolView,
    TypedFieldView,
    VerificationView,
    VoidedApprovalView,
)
from gawe.api.settings_runs import SettingsChanges
from gawe.auth.people_changes import STATES, PeopleChangeRefused

if TYPE_CHECKING:
    from gawe.api.people_runs import PeopleRuns
    from gawe.auth.people_changes import ChangeRequest, PeopleChange
    from gawe.maintenance.people import PeopleChangeJobs
from gawe.api.undo import UndoRefused, UndoRuns
from gawe.core.anchor import Anchorer
from gawe.core.approvals import (
    SYSTEM_ACTOR,
    ActionHashMismatchError,
    ApprovalAlreadyDecidedError,
    ApprovalExpiredError,
    ApprovalNotFoundError,
    ApprovalRecord,
    ApprovalService,
    ApprovalStore,
    ApproverNotAuthorizedError,
    Decision,
    Principal,
    RunFinishedError,
    SeparationOfDutiesError,
    step_decision,
)
from gawe.core.audit import AnchorPoint, AuditLog
from gawe.core.cancel import CancelOutcome, step_state
from gawe.core.cancel import cancel_outcome as finished_outcome
from gawe.core.document_attempts import (
    AttemptStore,
    DocumentAttempt,
    InMemoryAttemptStore,
    Outcome,
)
from gawe.core.fields import FREE_TEXT_LABEL, difference, fields, length
from gawe.core.maintenance import MaintenanceStore, run_target
from gawe.core.models import AuditEvent
from gawe.core.policy.signing import PolicySigner
from gawe.core.records import (
    ExecutionStore,
    StaleStateError,
    StepNotFoundError,
    StepRecord,
    StepStore,
)
from gawe.core.registry import RegistryError, ToolNotFoundError, ToolRegistry
from gawe.core.review import (
    InMemoryReviewStore,
    ReviewAlreadyDecidedError,
    ReviewItem,
    ReviewItemNotFoundError,
    ReviewStore,
    Status,
    Verdict,
)
from gawe.core.runs import MODEL_MODES, SOURCE_ID_PATTERN, RunNotFoundError, RunRecord, RunStore
from gawe.core.settings_versions import SettingsVersion
from gawe.core.sources import BUSY, COVERAGE_CODES, DocumentRef, DocumentSource, SourceError
from gawe.core.statemachine import RUN_TERMINAL, RunStatus, StepStatus
from gawe.core.telemetry import NoopTelemetry, Telemetry
from gawe.core.verification import READBACK_KIND
from gawe.engine.orchestrator import HandoffError, Orchestrator
from gawe.engine.recovery import resume_interrupted
from gawe.llm.planner import MAX_OBJECTIVE_CHARS
from gawe.maintenance.runner import MaintenanceRunner

ADMIN_ROLE = "admin"
# M30: who may read a tenant's settings and proposals.
SETTINGS_READERS = frozenset({"admin", "security_admin"})
# M33 D8: who sees people and their changes; only an admin proposes.
PEOPLE_MANAGERS = frozenset({"admin", "security_admin"})
# Profiles only the server starts runs for: never listed, never started by a request.
SERVER_PROFILES = frozenset({"undo", "settings", "people"})
AUDIT_ACTOR = "gawe.api"


REVIEWER_ROLE = "legal_reviewer"
_HANDOFF_SCAN_LIMIT = 500  # waiting runs read per listing, across tenants, oldest first


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _bounded(code: str) -> str:
    """A metric label from a source's code: known words only, so labels stay a small set."""
    return code if re.fullmatch(r"[a-z_]{1,40}", code) else "other"


@dataclass(frozen=True)
class Limits:
    max_document_chars: int = 200_000
    max_list: int = 100
    max_comment_chars: int = 2000


class ApiService:
    def __init__(
        self,
        *,
        orchestrator: Orchestrator,
        runs: RunStore,
        steps: StepStore,
        approval_service: ApprovalService,
        approval_store: ApprovalStore,
        registry: ToolRegistry,
        audit: AuditLog,
        background: Background,
        profiles: frozenset[str],
        undo: UndoRuns | None = None,
        settings: SettingsChanges | None = None,
        people: "PeopleRuns | None" = None,
        people_jobs: "PeopleChangeJobs | None" = None,
        record_presenter: RecordPresenter | None = None,
        limits: Limits | None = None,
        anchorer: Anchorer | None = None,
        maintenance: MaintenanceStore | None = None,
        maintenance_runner: MaintenanceRunner | None = None,
        reviews: ReviewStore | None = None,
        sources: Mapping[str, DocumentSource] | None = None,
        attempts: AttemptStore | None = None,
        telemetry: Telemetry | None = None,
        checked_not_enforced: Mapping[tuple[str, str], tuple[str, ...]] | None = None,
        executions: ExecutionStore | None = None,
        signer: PolicySigner | None = None,
        readback_tools: frozenset[tuple[str, str]] = frozenset(),
        clock: Callable[[], datetime] = _utc_now,
        model_modes: bool = False,
    ) -> None:
        # M29: whether runs may choose a scripted demo model mode (only under the demo model).
        self._model_modes = model_modes
        self._executions = executions
        self._signer = signer
        self._readback_tools = readback_tools
        self._checked_not_enforced = dict(checked_not_enforced or {})
        self._orch = orchestrator
        self._runs = runs
        self._steps = steps
        self._approvals = approval_service
        self._approval_store = approval_store
        self._registry = registry
        self._audit = audit
        self._background = background
        self._profiles = profiles
        self._undo = undo
        self._settings = settings
        self._people = people
        self._people_jobs = people_jobs
        self._record_presenter = record_presenter
        self._limits = limits or Limits()
        self._anchorer = anchorer or Anchorer(audit, [])
        self._maintenance = maintenance
        self._reviews = reviews or InMemoryReviewStore()
        self._sources = dict(sources or {})
        self._attempts = attempts or InMemoryAttemptStore()
        self._telemetry = telemetry or NoopTelemetry()
        self._clock = clock
        self.maintenance_runner = maintenance_runner

    # -- tools ----------------------------------------------------------------------------

    def list_tools(self, who: Identity) -> list[ToolView]:
        return [
            ToolView(
                name=m.name,
                version=m.version,
                description=m.description,
                side_effect_class=m.side_effect_class,
                risk_tier=m.risk_tier,
                required_roles=m.required_roles,
                input_schema=m.proposal_schema or m.input_schema,
            )
            for m in sorted(self._registry.list(), key=lambda m: m.name)
        ]

    def list_profiles(self, who: Identity) -> list[str]:
        """The profiles a run may be started with here, so the UI offers only those."""
        return sorted(self._profiles - SERVER_PROFILES)

    # -- runs -----------------------------------------------------------------------------

    def profile_inputs(self, who: Identity) -> dict[str, str]:
        """How each public profile gets its document; no record ids or document content."""
        return {
            profile: "source" if profile in self._sources else "upload"
            for profile in self.list_profiles(who)
        }

    def start_run(
        self,
        who: Identity,
        *,
        objective: str,
        profile: str,
        document: str | None = None,
        source_id: str | None = None,
        model_mode: str | None = None,
    ) -> RunView:
        """A profile with a source (IT access) takes `source_id`, never an uploaded document:
        the server fetches the text from that record in the caller's tenant. `model_mode`
        (M29) is accepted only when the API runs the scripted demo model."""
        if model_mode is not None:
            if not self._model_modes:
                raise BadRequestError("model_mode is only accepted under the scripted demo model")
            if model_mode not in MODEL_MODES:
                raise BadRequestError("model_mode must be honest or fooled")
        if not objective.strip():
            raise BadRequestError("objective is required")
        if len(objective) > MAX_OBJECTIVE_CHARS:
            raise BadRequestError(f"objective is longer than {MAX_OBJECTIVE_CHARS} characters")
        if profile in SERVER_PROFILES or profile not in self._profiles:
            raise BadRequestError("unknown profile")
        source = self._sources.get(profile)
        if source is None and source_id is not None:
            raise BadRequestError("this profile does not read from a source record")
        document_ref: DocumentRef | None = None
        if source is not None:
            if document is not None:
                raise BadRequestError("this profile reads its document from its source record")
            if source_id is None:
                raise BadRequestError("source_id is required for this profile")
            if re.fullmatch(SOURCE_ID_PATTERN, source_id) is None:
                raise BadRequestError("source_id is malformed")
            try:
                fetched = source.fetch(who.tenant_id, source_id)
            except SourceError as exc:
                self._refused_document(who, profile, source_id, exc.code)
                if exc.code == BUSY:
                    raise TooManyRequestsError(
                        "documents are being read; try again shortly", retry_after=5
                    ) from None
                raise BadRequestError(f"source record unavailable: {exc.code}") from None
            document, document_ref = fetched.text, fetched.ref
        if document is not None and len(document) > self._limits.max_document_chars:
            raise BadRequestError(
                f"document is longer than {self._limits.max_document_chars} characters"
            )
        try:
            run = self._orch.start_run(
                tenant_id=who.tenant_id,
                acting_user_id=who.user_id,
                roles=tuple(sorted(who.roles)),
                objective=objective,
                profile=profile,
                document=document,
                source_id=source_id,
                document_ref=document_ref,
                model_mode=model_mode,  # checked above
            )
        except ValueError as exc:
            raise BadRequestError(str(exc)) from exc
        if source_id is not None:
            self._record_attempt(who, profile, source_id, "accepted", run_id=run.run_id)
        self.kick(run.run_id)
        return self._run_view(run)

    def _refused_document(self, who: Identity, profile: str, source_id: str, code: str) -> None:
        """M37 D10: a refusal about the document counts in coverage; anything else (busy, an
        outage, no such record) only in telemetry, by code."""
        if code in COVERAGE_CODES:
            self._record_attempt(who, profile, source_id, "refused", code=code)
        else:
            self._telemetry.count(
                "gawe.document.attempts", outcome="not_counted", code=_bounded(code)
            )

    def _record_attempt(
        self,
        who: Identity,
        profile: str,
        source_id: str,
        outcome: Outcome,
        *,
        code: str | None = None,
        run_id: str | None = None,
    ) -> None:
        self._attempts.add(
            DocumentAttempt(
                attempt_id=str(uuid4()),
                tenant_id=who.tenant_id,
                profile=profile,
                source_id=source_id,
                outcome=outcome,
                code=code,
                run_id=run_id,
                acting_user_id=who.user_id,
                created_at=self._clock(),
            )
        )
        # Bounded labels only: ids stay in the database, never in metrics.
        self._telemetry.count("gawe.document.attempts", outcome=outcome, code=code or "none")

    # -- settings (M30) -------------------------------------------------------------------------

    def _settings_for(self, who: Identity, app: str | None = None) -> SettingsChanges:
        if self._settings is None or (app is not None and app != self._settings.settings.app):
            raise NotFoundError("unknown app")
        if not who.roles & SETTINGS_READERS:
            raise ForbiddenError("settings are for admins and security approvers")
        return self._settings

    @staticmethod
    def _version_view(version: SettingsVersion) -> SettingsVersionView:
        return SettingsVersionView(
            **version.model_dump(include=set(SettingsVersionView.model_fields), mode="python")
        )

    def settings_view(self, who: Identity) -> SettingsView:
        changes = self._settings_for(who)
        active_number = changes.settings.active_version(who.tenant_id)
        assert active_number is not None
        versions = changes.store.history(who.tenant_id, changes.settings.app)
        active = next(v for v in versions if v.version == active_number)
        return SettingsView(
            app=changes.settings.app,
            schema=changes.settings.schema(),
            active=self._version_view(active),
            versions=tuple(self._version_view(v) for v in reversed(versions)),
        )

    def _proposal_view(self, version: SettingsVersion) -> ProposalView:
        status = None
        if version.run_id is not None:
            with contextlib.suppress(RunNotFoundError):
                status = self._runs.get(version.run_id).status.value
        return ProposalView(
            proposal=self._version_view(version),
            dry_run=version.dry_run,
            run_id=version.run_id,
            run_status=status,
        )

    def settings_proposal(self, who: Identity, version: int) -> ProposalView:
        changes = self._settings_for(who)
        found = changes.store.get(who.tenant_id, changes.settings.app, version)
        if found is None or found.base_version is None:
            raise NotFoundError("proposal not found")
        return self._proposal_view(found)

    def propose(self, who: Identity, app: str, values: Mapping[str, Any]) -> ProposalView:
        """The route's call: an admin proposes `values` for `app`."""
        self._settings_for(who, app)
        proposal, _ = self.propose_settings(who, values)
        return self._proposal_view(
            self._settings.store.get(who.tenant_id, proposal.app, proposal.version)  # type: ignore[union-attr, arg-type]
        )

    def propose_settings(
        self, who: Identity, values: Mapping[str, Any], *, dry_run: Mapping[str, Any] | None = None
    ) -> tuple[Any, RunView]:
        """M30: store a proposed settings version and start the run that applies it once a
        security approver agrees. Only an admin proposes; bad values are refused with fields."""
        if self._settings is None:
            raise NotFoundError("this app has no settings")
        proposal, run = self._settings.propose(who, values, self._orch.start_run, dry_run=dry_run)
        self.kick(run.run_id)
        return proposal, self._run_view(self._runs.get(run.run_id))

    def propose_people_change(
        self, who: Identity, request: "ChangeRequest"
    ) -> tuple["PeopleChange", RunView | None]:
        """M33: record a change to a person. A removal or a disable applies at once; anything
        that adds starts the run that applies it once a security approver agrees. Raises
        `PeopleChangeRefused` with its code; only an admin proposes."""
        if self._people is None:
            raise PeopleUnavailableError()
        change, run = self._people.propose(who, request, self._orch.start_run)
        if run is None:
            return change, None
        self.kick(run.run_id)
        return change, self._run_view(self._runs.get(run.run_id))

    # -- people (M33 D8) ------------------------------------------------------------------

    def _people_for(self, who: Identity, roles: frozenset[str] = PEOPLE_MANAGERS) -> "PeopleRuns":
        if self._people is None:
            raise PeopleUnavailableError()
        if not who.roles & roles:
            raise ForbiddenError(
                "only an admin proposes people changes"
                if roles == frozenset({"admin"})
                else "only admins and security admins see people"
            )
        return self._people

    @staticmethod
    def _people_change_view(change: "PeopleChange") -> PeopleChangeView:
        return PeopleChangeView(
            change_id=change.id,
            kind=change.kind,
            subject=change.subject,
            email=change.email,
            name=change.display_name,
            roles_added=change.roles_added,
            roles_removed=change.roles_removed,
            needs_approval=change.needs_approval,
            base_revision=change.base_revision,
            proposed_by=change.proposed_by,
            source=change.source,
            run_id=change.run_id,
            approval_id=change.approval_id,
            state=change.state,
            code=change.code,
            created_at=change.created_at,
            settled_at=change.settled_at,
        )

    def people_members(self, who: Identity) -> list[MemberView]:
        people = self._people_for(who)
        return [
            MemberView(
                user_id=m.user_id,
                email=m.email,
                name=m.display_name,
                status=m.status,
                linked=m.linked,
                roles=tuple(sorted(m.roles)),
                revision=m.revision,
            )
            for m in people.store.members(who.tenant_id)
            if m.kind == "person"
        ]

    def people_changes(
        self, who: Identity, *, subject: str | None, state: str | None, limit: int
    ) -> list[PeopleChangeView]:
        people = self._people_for(who)
        if state is not None and state not in STATES:
            raise BadRequestError("unknown state")
        changes = people.store.list(
            who.tenant_id, subject=subject, state=state, limit=min(limit, self._limits.max_list)
        )
        return [self._people_change_view(c) for c in changes]

    def people_change(self, who: Identity, change_id: str) -> PeopleChangeView:
        people = self._people_for(who)
        change = people.store.get(who.tenant_id, change_id)
        if change is None:
            raise NotFoundError("change not found")
        return self._people_change_view(change)

    def propose_people(self, who: Identity, request: "ChangeRequest") -> PeopleProposalView:
        """The route's call: an admin proposes; a refusal is answered with its code only."""
        people = self._people_for(who, frozenset({"admin"}))
        roles_now = {m.user_id: m.roles for m in people.store.members(who.tenant_id)}
        try:
            change, run = self.propose_people_change(who, request)
        except PeopleChangeRefused as exc:
            raise PeopleRefusedError(exc.code) from None
        # Before: the person as they were just before; a new invite had nobody.
        before = roles_now.get(change.subject, frozenset()) if change.subject else frozenset()
        preview = people.preview(change, frozenset(before))
        return PeopleProposalView(
            change=self._people_change_view(change),
            preview=PeoplePreviewView(
                roles_before=tuple(preview["roles_before"]),
                roles_after=tuple(preview["roles_after"]),
                added_roles=tuple(
                    RoleUseView(
                        role=role,
                        approves=tuple({"rule_id": i, "reason": r} for i, r in use.approves),
                        requires=use.requires,
                        marks_done=use.marks_done,
                    )
                    for role, use in preview["added_role_uses"].items()
                ),
                reads_every_run=preview["reads_every_run"],
            ),
            run=run,
        )

    def request_undo(self, who: Identity, run_id: str, step_id: str) -> RunView:
        run = self._own_run(who, run_id)
        step = self._find_step(run_id, step_id)
        if step is None:
            raise NotFoundError("step not found")
        if self._undo is None:
            raise UndoRefused("not_reversible")
        undone = self._undo.request(who, run, step)
        self.kick(undone.run_id)
        return self._run_view(self._runs.get(undone.run_id))

    def undo_view(self, who: Identity, run_id: str, step_id: str) -> dict[str, Any]:
        run = self._own_run(who, run_id)
        if self._find_step(run_id, step_id) is None:
            raise NotFoundError("step not found")
        records = [] if self._undo is None else self._undo.r.undo.for_run(who.tenant_id, run_id)
        record = next((r for r in records if r.step_id == step_id), None)
        later = []
        after = False
        for item in run.plan.steps if run.plan else ():
            if item.id == step_id:
                after = True
                continue
            if after and any(
                isinstance(v, dict)
                and isinstance(v.get("$ref"), str)
                and v["$ref"].split(".output")[0] == step_id
                for v in item.args.values()
            ):
                step = self._find_step(run_id, item.id)
                later.append(
                    {
                        "step_id": item.id,
                        "tool": item.tool,
                        "outcome": step.status.value if step else "pending",
                    }
                )
        return {
            "record": record.model_dump(mode="json") if record else None,
            "later_steps": later,
            "notice": "Effects of later steps stay as they are.",
        }

    def get_run(self, who: Identity, run_id: str) -> RunView:
        return self._run_view(self._own_run(who, run_id))

    def verification_evidence(self, who: Identity, run_id: str) -> list[VerificationView]:
        run = self._own_run(who, run_id)
        return self._verification_views(run)

    def _verification_views(self, run: RunRecord) -> list[VerificationView]:
        if self._maintenance is None:
            return []
        views = [
            VerificationView(
                job_id=j.job_id,
                step_id=run_target(j).step_id,
                plan_version=run_target(j).plan_version,
                operation_key=j.operation_key,
                action_hash=run_target(j).action_hash,
                generation=int(j.payload.get("generation", 0)),
                deadline=j.deadline,
                due_at=j.due_at,
                outcome=j.result.get("outcome") if j.result else None,
                code=j.result.get("code") if j.result else j.evidence.get("code"),
                protocol_error=j.protocol_error,
                evidence=j.evidence,
            )
            for j in self._maintenance.for_run(run.tenant_id, run.run_id)
            if j.kind == READBACK_KIND
        ]
        if self._record_presenter is not None:
            for i, view in enumerate(views):
                step = self._find_step(run.run_id, view.step_id)
                if (
                    step is not None
                    and view.plan_version == run.plan_version
                    and view.action_hash == step.action_hash
                    and view.generation == step.authorization_generation
                ):
                    views[i] = view.model_copy(
                        update={
                            "record_evidence": self._record_presenter.project(
                                run, step, verification=view
                            )
                        }
                    )
        return views

    def list_runs(self, who: Identity, *, limit: int = 50) -> list[RunView]:
        limit = max(1, min(limit, self._limits.max_list))
        # M32: a service lists only the runs it started, filtered in the store before the limit.
        starter = who.user_id if who.is_service else None
        runs = self._runs.list_for_tenant(who.tenant_id, limit=limit, acting_user_id=starter)
        return [self._run_view(r) for r in runs]

    def cancel_run(self, who: Identity, run_id: str) -> RunView:
        run = self._own_run(who, run_id)
        self._require_owner_or_admin(who, run)
        # The stored id, not the caller's spelling of it (M39 D7: one gate per run).
        cancelled, outcome = self._orch.cancel(run.run_id, by=who.user_id)
        return self._run_view(cancelled, cancel_outcome=outcome)

    def resume_run(self, who: Identity, run_id: str) -> RunView:
        """Ask for the run to be driven again (for example after a server restart)."""
        run = self._own_run(who, run_id)
        self._require_owner_or_admin(who, run)
        pending_evidence = self._maintenance is not None and any(
            not j.continued and j.kind == READBACK_KIND
            for j in self._maintenance.for_run(run.tenant_id, run_id)
        )
        if run.status not in RUN_TERMINAL or pending_evidence:
            self.kick(run.run_id)
        return self._run_view(run)

    # -- approvals ------------------------------------------------------------------------

    def inbox(self, who: Identity) -> list[ApprovalView]:
        """Open approvals this person could decide right now."""
        views: list[ApprovalView] = []
        for record in self._approval_store.open_approvals():
            if record.approver_role not in who.roles or record.requested_by == who.user_id:
                continue
            if self._approvals.subject_of(record) == who.user_id:
                continue  # M33 D3: nobody is offered a change to their own access
            run = self._find_run(record.run_id)
            if run is None or run.tenant_id != who.tenant_id:
                continue
            step = self._find_step(record.run_id, record.step_id)
            if step is None or step.status is not StepStatus.AWAITING_APPROVAL:
                continue  # the run ended or moved on; the approval is stale
            views.append(self._approval_view(record, run, step))
        return views[: self._limits.max_list]

    def decide(
        self,
        who: Identity,
        approval_id: str,
        *,
        decision: Decision,
        action_hash: str,
        comment: str | None = None,
    ) -> ApprovalView:
        if comment is not None and len(comment) > self._limits.max_comment_chars:
            raise BadRequestError("comment is too long")
        try:
            record = self._approval_store.get(approval_id)
        except ApprovalNotFoundError:
            raise NotFoundError("approval not found") from None
        run = self._find_run(record.run_id)
        if run is None or run.tenant_id != who.tenant_id:
            raise NotFoundError("approval not found")
        try:
            decided = self._approvals.decide(
                approval_id,
                decider=Principal(who.user_id, who.roles),
                decision=decision,
                action_hash=action_hash,
                comment=comment,
            )
        except (SeparationOfDutiesError, ApproverNotAuthorizedError) as exc:
            raise ForbiddenError(str(exc)) from exc
        except ActionHashMismatchError as exc:
            raise ConflictError(str(exc)) from exc
        except (ApprovalExpiredError, ApprovalAlreadyDecidedError) as exc:
            raise ConflictError(str(exc)) from exc
        except RunFinishedError as exc:
            raise RunFinishedConflict(str(exc)) from exc
        self.kick(decided.run_id)
        step = self._find_step(decided.run_id, decided.step_id)
        if step is None:
            raise NotFoundError("approval not found")
        return self._approval_view(decided, run, step)

    # -- hand-offs (M20) -----------------------------------------------------------------

    def handoffs(self, who: Identity) -> list[HandoffView]:
        """Prepared steps in this tenant that this person could mark right now."""
        views: list[HandoffView] = []
        waiting = self._runs.list_by_status(
            {RunStatus.WAITING_FOR_PERSON}, limit=_HANDOFF_SCAN_LIMIT
        )
        for run in waiting:
            if run.tenant_id != who.tenant_id or run.acting_user_id == who.user_id:
                continue
            for planned in run.plan.steps if run.plan else ():
                step = self._find_step(run.run_id, planned.id)
                if (
                    step is None
                    or step.status is not StepStatus.PREPARED
                    or step.handoff is None
                    or step.handoff.role not in who.roles
                ):
                    continue
                views.append(self._handoff_view(run, step))
        return views[: self._limits.max_list]

    def mark_handoff(
        self,
        who: Identity,
        run_id: str,
        step_id: str,
        *,
        done: bool,
        action_hash: str,
        reference: str | None = None,
    ) -> HandoffView:
        """Record that a person did (or didn't) carry out a prepared action, then let the run go
        on. Another tenant's run, or a step that was never handed off, is not found."""
        run = self._find_run(run_id)
        if run is None or run.tenant_id != who.tenant_id:
            raise NotFoundError("hand-off not found")
        step = self._find_step(run_id, step_id)
        if step is None or step.handoff is None:
            raise NotFoundError("hand-off not found")
        try:
            marked = self._orch.mark_handoff(
                run_id,
                step_id,
                user_id=who.user_id,
                roles=who.roles,
                done=done,
                action_hash=action_hash,
                reference=reference,
            )
        except HandoffError as exc:
            code = str(exc)
            if code in {"role_required", "requester_cannot_mark"}:
                raise ForbiddenError(code) from exc
            if code == "reference_invalid":
                raise BadRequestError(code) from exc
            raise ConflictError(code) from exc
        except StaleStateError as exc:
            raise ConflictError("not_waiting_for_a_person") from exc
        self.kick(run.run_id)
        return self._handoff_view(run, marked)

    # -- next-day review -----------------------------------------------------------------

    def review_items(
        self, who: Identity, *, status: Status | None = "open"
    ) -> list[ReviewItemView]:
        """The tenant's review items, for someone who may give a verdict."""
        self._require_reviewer(who)
        items = self._reviews.list(who.tenant_id, status=status, limit=self._limits.max_list)
        return [_review_view(i) for i in items]

    def review_verdict(self, who: Identity, item_id: str, *, verdict: Verdict) -> ReviewItemView:
        """Record `confirmed` or `missed_risk`, once, by a reviewer who did not start the run."""
        self._require_reviewer(who)
        try:
            item = self._reviews.get(who.tenant_id, item_id)
        except ReviewItemNotFoundError:
            raise NotFoundError("review item not found") from None
        run = self._find_run(item.run_id)
        if run is None or run.tenant_id != who.tenant_id:
            raise NotFoundError("review item not found")
        if run.acting_user_id == who.user_id:
            raise ForbiddenError("the person who started a run cannot review it")
        try:
            decided = self._reviews.decide(
                who.tenant_id,
                item_id,
                verdict=verdict,
                decided_by=who.user_id,
                decided_at=self._clock(),
            )
        except ReviewAlreadyDecidedError as exc:
            raise ConflictError(str(exc)) from exc
        return _review_view(decided)

    @staticmethod
    def _require_reviewer(who: Identity) -> None:
        if REVIEWER_ROLE not in who.roles:
            raise ForbiddenError(f"reviewing needs the {REVIEWER_ROLE} role")

    # -- audit ----------------------------------------------------------------------------

    def audit_events(self, who: Identity, run_id: str) -> list[AuditEventView]:
        self._own_run(who, run_id)
        return [_event_view(e) for e in self._audit.events(run_id)]

    def verify_audit(
        self, who: Identity, run_id: str, *, anchor: AnchorPoint | None = None
    ) -> AuditVerificationView:
        """Check the chain, and against `anchor` (the caller's own copy) or the stored anchor.

        A mismatched or invalid anchor makes `ok` false. Hashes the caller sent are never echoed.
        """
        run = self._own_run(who, run_id)
        try:
            check = self._anchorer.verify(run, caller=anchor)
        except ValueError:
            raise BadRequestError(
                "anchor must be a positive sequence number and a lowercase SHA-256 hash"
            ) from None
        chain = check.chain
        record, evidence = check.record, check.evidence
        if record is not None:
            seq: int | None = record.point.seq
        else:
            seq = anchor.seq if anchor is not None else None
        return AuditVerificationView(
            ok=check.ok,
            checked=chain.checked,
            head=chain.head,
            failed_seq=chain.failed_seq,
            reason=chain.reason,
            anchor=AnchorView(
                status=check.status,
                source=check.source,
                sink=record.sink if record is not None else None,
                external=evidence.external if evidence is not None else False,
                seq=seq,
                anchored_at=record.anchored_at if record is not None else None,
                timestamped_at=evidence.timestamped_at if evidence is not None else None,
                events_after_anchor=chain.events_after_anchor,
            ),
        )

    def events_after(
        self, who: Identity, run_id: str, *, after_seq: int = 0, limit: int = 200
    ) -> EventsPage:
        run = self._own_run(who, run_id)
        events = [e for e in self._audit.events(run_id) if e.seq > after_seq][:limit]
        finished = run.status in RUN_TERMINAL and len(events) < limit
        return EventsPage(
            events=tuple(_event_view(e) for e in events),
            run_status=run.status.value,
            finished=finished,
        )

    # -- step trace (M23) ----------------------------------------------------------------

    def step_trace(self, who: Identity, run_id: str, step_id: str) -> StepTraceView:
        """One step's records joined by hash and key, with the links that fail named as gaps."""
        run = self._own_run(who, run_id)
        planned = {s.id for s in run.plan.steps} if run.plan else set()
        step = self._find_step(run_id, step_id) if step_id in planned else None
        if step is None:
            raise NotFoundError("step not found")
        jobs = (
            [
                j
                for j in self._maintenance.for_run(run.tenant_id, run_id)
                if j.kind == READBACK_KIND and j.step_id == step_id
            ]
            if self._maintenance is not None
            else []
        )
        records = step_trace.StepRecords(
            run=run,
            step=step,
            approvals=self._approval_store.for_step(run_id, step_id),
            attempts=(
                self._executions.attempts(run_id, step_id) if self._executions is not None else []
            ),
            readback_jobs=jobs,
            events=self._audit.events(run_id),
            has_readback=(step.tool, step.tool_version) in self._readback_tools,
            conditions=self._checked_not_enforced.get((step.tool, step.tool_version), ()),
        )
        return step_trace.trace(records, self._signer)

    # -- internals ------------------------------------------------------------------------

    def _own_run(self, who: Identity, run_id: str) -> RunRecord:
        run = self._find_run(run_id)
        if run is None or run.tenant_id != who.tenant_id:
            raise NotFoundError("run not found")
        if who.is_service and run.acting_user_id != who.user_id:
            # M32 (D7): a service sees only runs it started; another's run doesn't exist for it.
            raise NotFoundError("run not found")
        return run

    def _find_run(self, run_id: str) -> RunRecord | None:
        try:
            return self._runs.get(run_id)
        except RunNotFoundError:
            return None
        except ValueError:  # a malformed id cannot name a run
            return None

    def _find_step(self, run_id: str, step_id: str) -> StepRecord | None:
        try:
            return self._steps.get(run_id, step_id)
        except StepNotFoundError:
            return None

    @staticmethod
    def _require_owner_or_admin(who: Identity, run: RunRecord) -> None:
        # M32 (D7): the kind comes first, so a service holding admin gets no override.
        if who.is_service and run.acting_user_id != who.user_id:
            raise ForbiddenError("a service can act only on runs it started")
        if run.acting_user_id != who.user_id and ADMIN_ROLE not in who.roles:
            raise ForbiddenError("only the person who started the run, or an admin, can do this")

    def recover_interrupted(self) -> list[str]:
        """Drive every unfinished run again, and settle settings proposals a crash left without
        a run (M30). Call once at startup; safe to call repeatedly."""
        if self._settings is not None:
            self._settings.recover()
        resumed = resume_interrupted(self._runs, self.kick)
        if self._people_jobs is not None:
            # M33: the sweep's pass, once: orphans, expired approvals, runs ended unsettled.
            self._people_jobs.run_once()
        return resumed

    def kick(self, run_id: str) -> None:
        """Drive the run on the background pool (resume, recovery, scheduled continuation)."""
        self._background.submit(lambda: self._advance(run_id))

    def _advance(self, run_id: str) -> None:
        try:
            self._orch.advance(run_id)
        except ApiError:
            raise
        except Exception as exc:
            # Leave the run where it is (it can be resumed); record only the error class.
            self._audit.record(
                run_id, "run.advance_error", AUDIT_ACTOR, {"error": type(exc).__name__}
            )
            run = self._runs.get(run_id)
            if run.status in RUN_TERMINAL:
                self._anchorer.anchor_run(run)

    def _run_view(self, run: RunRecord, *, cancel_outcome: CancelOutcome | None = None) -> RunView:
        """`cancel_outcome` is a cancel's own, for its response; otherwise a run with a
        registered cancel reports it `cancelled` once the run is, else `pending` (M39 D7)."""
        steps: list[StepView] = []
        cancel_states: list[CancelStepView] = []
        evidence = self._verification_views(run)
        approvals: dict[str, list[ApprovalRecord]] = {}
        for record in self._approval_store.for_run(run.run_id):
            approvals.setdefault(record.step_id, []).append(record)
        for planned in run.plan.steps if run.plan else ():
            step = self._find_step(run.run_id, planned.id)
            if step is None:
                continue
            decision = step.policy_decision or run.decisions.get(step.step_id)
            matched = next(
                (
                    v
                    for v in evidence
                    if v.step_id == step.step_id
                    and v.plan_version == run.plan_version
                    and v.action_hash == step.action_hash
                    # M39 D5: the current generation's intent, never a superseded one's.
                    and v.generation == step.authorization_generation
                ),
                None,
            )
            steps.append(
                StepView(
                    record_evidence=(
                        matched.record_evidence
                        if matched
                        else self._record_presenter.project(run, step)
                        if self._record_presenter
                        else None
                    ),
                    step_id=step.step_id,
                    tool=step.tool,
                    status=step.status.value,
                    depends_on=step.depends_on,
                    policy_outcome=decision.outcome if decision else None,
                    policy_rule_ids=decision.rule_ids if decision else (),
                    policy_checks=tuple(
                        CheckView(rule_id=c.rule_id, path=c.path, op=c.op, unreadable=c.unreadable)
                        for c in (decision.checks if decision else ())
                    ),
                    approver_role=decision.approver_role if decision else None,
                    action_hash=step.action_hash,
                    error=step.error,
                    checked_not_enforced=self._checked_not_enforced.get(
                        (step.tool, step.tool_version), ()
                    ),
                    handoff=(
                        HandoffMarkView(
                            role=step.handoff.role,
                            marked_by=step.handoff.by,
                            marked_at=step.handoff.at,
                            reference=step.handoff.reference,
                        )
                        if step.handoff
                        else None
                    ),
                    verification=matched,
                    decision=_decision_view(
                        step_decision(approvals.get(step.step_id, ()), step.action_hash)
                    ),
                    voided_approvals=(voided := _voided_views(approvals.get(step.step_id, ()))),
                    asking_again=bool(voided) and step.status is StepStatus.AWAITING_APPROVAL,
                )
            )
            if cancel_outcome is not None or run.cancel_requested_at is not None:
                cancel_states.append(self._cancel_state(step, matched))
        cancel: CancelView | None = None
        if cancel_outcome is not None or run.cancel_requested_at is not None:
            outcome: CancelOutcome = (
                cancel_outcome
                if cancel_outcome == "already_finished"
                else finished_outcome(run)  # D7: `cancelled` only once the run is finished
            )
            cancel = CancelView(outcome=outcome, steps=tuple(cancel_states))
        return RunView(
            run_id=run.run_id,
            objective=run.objective,
            profile=run.profile,
            source_id=run.source_id,
            source_version=(
                DocumentRefView(**run.document_ref.model_dump())
                if run.document_ref is not None
                else None
            ),
            model_mode=run.model_mode,
            settings_version=run.settings_version,
            status=run.status.value,
            error=run.error,
            acting_user_id=run.acting_user_id,
            plan_version=run.plan_version,
            created_at=run.created_at,
            completed_at=run.completed_at,
            steps=tuple(steps),
            cancel=cancel,
        )

    def _cancel_state(self, step: StepRecord, matched: VerificationView | None) -> CancelStepView:
        """One step's state in a cancel's block, by `gawe.core.cancel.step_state`."""
        try:
            write = self._registry.get(step.tool, step.tool_version).side_effect_class != "read"
        except RegistryError:
            write = True  # an unregistered tool is never taken for a harmless read
        attempts = (
            self._executions.attempts(step.run_id, step.step_id)
            if self._executions is not None
            else []
        )
        result = {"outcome": matched.outcome} if matched and matched.outcome else None
        state = step_state(step.status, write=write, attempts=attempts, intent_result=result)
        return CancelStepView(step_id=step.step_id, state=state)

    def _approval_view(
        self, record: ApprovalRecord, run: RunRecord, step: StepRecord
    ) -> ApprovalView:
        decision = step.policy_decision or run.decisions.get(step.step_id)
        manifest = self._registry.get(step.tool, step.tool_version)
        snapshot = record.resolved_args or step.resolved_args
        classes = manifest.field_classes or {}
        shown = fields(snapshot, classes)
        return ApprovalView(
            model_mode=run.model_mode,
            record_evidence=(
                self._record_presenter.project(run, step, args=snapshot, digest=record.action_hash)
                if self._record_presenter
                else None
            ),
            approval_id=record.approval_id,
            run_id=record.run_id,
            step_id=record.step_id,
            tool=step.tool,
            risk_tier=manifest.risk_tier,
            resolved_args=record.resolved_args or step.resolved_args,
            preparation=record.preparation,
            action_hash=record.action_hash,
            approver_role=record.approver_role,
            reason=decision.reason if decision else "",
            requested_by=record.requested_by,
            requested_at=record.requested_at,
            expires_at=record.expires_at,
            decision=record.decision,
            decided_by=record.decided_by,
            comment=None if record.decided_by == SYSTEM_ACTOR else record.comment,
            typed_fields=tuple(
                TypedFieldView(path=f.path, value=f.value) for f in shown if f.kind == "typed"
            ),
            free_text_fields=tuple(
                FreeTextFieldView(
                    path=f.path, label=FREE_TEXT_LABEL, length=length(f.value), content=f.value
                )
                for f in shown
                if f.kind == "free_text"
            ),
            difference=self._difference(record, run, step, snapshot, classes),
            history=tuple(
                HistoryItemView.model_validate(item)
                for item in record.preparation.get("history") or ()
            ),
        )

    def _handoff_view(self, run: RunRecord, step: StepRecord) -> HandoffView:
        assert step.handoff is not None and step.action_hash is not None
        decision = step.policy_decision or run.decisions.get(step.step_id)
        manifest = self._registry.get(step.tool, step.tool_version)
        shown = fields(step.resolved_args, manifest.field_classes or {})
        return HandoffView(
            run_id=run.run_id,
            step_id=step.step_id,
            tool=step.tool,
            risk_tier=manifest.risk_tier,
            resolved_args=step.resolved_args,
            preparation=step.preparation,
            action_hash=step.action_hash,
            role=step.handoff.role,
            policy_outcome=decision.outcome if decision else None,
            reason=decision.reason if decision else "",
            requested_by=run.acting_user_id,
            status=step.status.value,
            marked_by=step.handoff.by,
            marked_at=step.handoff.at,
            reference=step.handoff.reference,
            typed_fields=tuple(
                TypedFieldView(path=f.path, value=f.value) for f in shown if f.kind == "typed"
            ),
            free_text_fields=tuple(
                FreeTextFieldView(
                    path=f.path, label=FREE_TEXT_LABEL, length=length(f.value), content=f.value
                )
                for f in shown
                if f.kind == "free_text"
            ),
        )

    def _difference(
        self,
        record: ApprovalRecord,
        run: RunRecord,
        step: StepRecord,
        snapshot: Mapping[str, Any],
        classes: Mapping[str, str],
    ) -> DifferenceView:
        previous = self._approval_store.latest_approved(
            tenant_id=run.tenant_id,
            tool=step.tool,
            exclude_id=record.approval_id,
            decided_before=record.decided_at,
        )
        if previous is None:
            return DifferenceView()
        try:
            earlier = self._registry.get(step.tool, previous.tool_version).field_classes or {}
        except ToolNotFoundError:
            earlier = {}  # unknown version: every earlier value counts as free text
        changes = difference(snapshot, classes, previous.record.resolved_args, earlier)
        return DifferenceView(
            previous_approval_id=previous.record.approval_id,
            previous_decided_at=previous.record.decided_at,
            changes=tuple(
                ChangeView(
                    path=c.path, kind=c.kind, change=c.change, before=c.before, after=c.after
                )
                for c in changes
            ),
        )


def _review_view(item: ReviewItem) -> ReviewItemView:
    return ReviewItemView(
        item_id=item.item_id,
        day=item.day,
        run_id=item.run_id,
        step_id=item.step_id,
        action_hash=item.action_hash,
        reason=item.reason,
        key_id=item.key_id,
        status=item.status,
        created_at=item.created_at,
        decided_by=item.decided_by,
        decided_at=item.decided_at,
    )


def _event_view(event: AuditEvent) -> AuditEventView:
    return AuditEventView(
        seq=event.seq,
        type=event.type,
        actor=event.actor,
        payload_hash=event.payload_hash,
        hash=event.hash,
        ts=event.ts,
    )


def _voided_views(records: Iterable[ApprovalRecord]) -> tuple[VoidedApprovalView, ...]:
    """M39 D3: the step's voided approvals, oldest first."""
    out = []
    for r in sorted(records, key=lambda r: (r.request_seq or 0, r.requested_at)):
        if r.voided_at is None or r.void_reason is None:
            continue
        assert r.decided_by is not None and r.decided_at is not None
        out.append(
            VoidedApprovalView(
                decided_by=r.decided_by,
                decided_at=r.decided_at,
                voided_at=r.voided_at,
                reason=r.void_reason,
            )
        )
    return tuple(out)


def _decision_view(record: ApprovalRecord | None) -> DecisionView | None:
    """M34: a person's reason as `comment`; GAWE's own closure reason as `closed_because` only, so
    it is never read as a person's words."""
    if record is None or record.decision is None:
        return None
    assert record.decided_by is not None and record.decided_at is not None
    system = record.decided_by == SYSTEM_ACTOR
    return DecisionView(
        outcome=record.decision,
        decided_by=record.decided_by,
        decided_at=record.decided_at,
        comment=None if system else record.comment,
        closed_because=record.comment if system else None,
    )
