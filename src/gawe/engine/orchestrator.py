"""Drives a run from objective to a terminal state.

`advance(run_id)` is re-entrant and idempotent: it does as much as it can, then stops because the
run finished or is waiting for a human. After an approval is decided, call it again. All progress
lives in the stores, so a crashed process loses nothing and a restarted one continues:

* the plan is saved before any step exists, so a restart never re-plans;
* every step moves through the step state machine, one compare-and-set at a time;
* the signed policy decision for each step is saved, so an approved step runs under exactly the
  decision a human approved;
* only the executor runs tools, and it re-checks authorization itself.

Steps run one at a time in plan order, each as soon as its dependencies have succeeded. Any policy
denial or human rejection ends the run as `denied`; any step failure ends it as `failed`. Steps
that can no longer run are failed with a reason rather than left dangling.

Audit events and telemetry carry ids, hashes and status codes only, never prompts, document text,
tool arguments or outputs.

Ending a run (M39 D7) is several writes, in this order: the run's open approvals are closed,
the run turns terminal, the required completion bookkeeping runs (`settle_finished`: settling
a governed proposal or an undo record), and `finalized_at` is set last. A run is **finished**
only once that mark is set. A crash or a failing hook between them leaves a terminal run
without the mark, which the next `advance` (the `run_finish` sweep, startup recovery) finishes:
every part is idempotent. `settle_finished` returns False to defer, as an undo does while its
restore is still being read back; the read-back's continuation finishes the run then.

`on_finished` is best-effort evidence (anchoring the audit head): called once the run ends and
after new post-terminal verification evidence is appended, after the last audit event. It can
never fail or hold up the run.
"""

import contextlib
import logging
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from jsonschema import Draft202012Validator

from gawe.core.approvals import ApprovalAlreadyOpenError, ApprovalService
from gawe.core.audit import AuditLog
from gawe.core.authority import RUN_ENDING
from gawe.core.cancel import (
    CANCELLED,
    CancelGate,
    CancelOutcome,
    InMemoryCancelGate,
    admit,
    cancel_outcome,
    refusal,
    run_key,
)
from gawe.core.canonical import canonical_json, sha256_hex
from gawe.core.executor import ConcurrentExecutionError, ExecutionRefusedError, Executor
from gawe.core.history import HISTORY_VARIABLE, History, HistoryRead
from gawe.core.maintenance import run_target
from gawe.core.models import REF_KEY, Plan, PolicyDecision, is_ref
from gawe.core.policy.audit_payload import decided_payload
from gawe.core.policy.engine import PolicyEngine
from gawe.core.policy.rules import EvaluationContext
from gawe.core.preparation import ActionVariables, PreparationError, Preparer
from gawe.core.records import ExecutionStore, Handoff, StaleStateError, StepRecord, StepStore
from gawe.core.refs import RefResolutionError, resolve_args
from gawe.core.registry import RegistryError, ToolRegistry
from gawe.core.runs import ModelMode, RunRecord, RunStore, StaleRunError
from gawe.core.sources import DocumentRef
from gawe.core.statemachine import RUN_TERMINAL, STEP_TERMINAL, RunStatus, StepStatus
from gawe.core.telemetry import NoopTelemetry, Telemetry
from gawe.core.undo import legacy_restore_version
from gawe.core.verification import READBACK_KIND
from gawe.llm.planner import Planner, PlanningError
from gawe.llm.provider import LLMUnavailableError, RequestContext, content_sha256
from gawe.llm.reader import Findings, Reader, ReaderError

log = logging.getLogger("gawe.engine")

ACTOR = "gawe.orchestrator"
_RUN_TERMINAL = RUN_TERMINAL
_IN_FLIGHT = frozenset({StepStatus.EXECUTING, StepStatus.VERIFYING})
_UNDISPATCHED = frozenset(
    {
        StepStatus.PENDING,
        StepStatus.READY,
        StepStatus.POLICY_CHECKED,
        StepStatus.AWAITING_APPROVAL,
        StepStatus.APPROVED,
    }
)
_BAD_UPSTREAM = frozenset(
    {
        StepStatus.FAILED,
        StepStatus.DENIED,
        StepStatus.REJECTED,
        StepStatus.VERIFICATION_BLOCKED,
        StepStatus.VERIFICATION_UNKNOWN,
        StepStatus.NOT_DONE_BY_PERSON,
    }
)
# What lets a dependant start: the engine's own success, or a person saying they did it (M20).
_DONE = frozenset({StepStatus.SUCCEEDED, StepStatus.DONE_BY_PERSON})


class HandoffError(Exception):
    """A hand-off mark was refused; the message is a short code."""


class PlanningUnavailableError(Exception):
    """This orchestrator was built without a planner (maintenance-only process)."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Orchestrator:
    def __init__(
        self,
        *,
        runs: RunStore,
        steps: StepStore,
        executions: ExecutionStore,
        registry: ToolRegistry,
        policy: PolicyEngine,
        executor: Executor,
        approvals: ApprovalService,
        planner: Planner | None,
        audit: AuditLog,
        reader: Reader | None = None,
        telemetry: Telemetry | None = None,
        variables: Callable[[RunRecord], Mapping[str, Any]] | None = None,
        preparers: Mapping[tuple[str, str], Preparer] | None = None,
        action_variables: Mapping[tuple[str, str], ActionVariables] | None = None,
        on_finished: Callable[[RunRecord], object] | None = None,
        settle_finished: Callable[[RunRecord], bool] | None = None,
        clock: Callable[[], datetime] = _utc_now,
        prepare_only: Mapping[tuple[str, str], str] | None = None,
        history: History | None = None,
        settings_version: Callable[[str], int | None] | None = None,
        trusted_plans: Mapping[str, Callable[[RunRecord], Plan]] | None = None,
        source_arguments: Mapping[str, str] | None = None,
        source_mismatch_code: str = "wrong_source",
        gate: CancelGate | None = None,
    ) -> None:
        # M39 D7: registration takes it exclusively; admissions, decisions and terminal
        # transitions shared. The executor's attempts and the approval service share it.
        self._gate: CancelGate = gate if gate is not None else InMemoryCancelGate()
        # M30: profiles whose one plan the server writes (a settings change), never a model.
        self._trusted_plans = dict(trusted_plans or {})
        self._source_arguments = dict(source_arguments or {})
        self._source_mismatch_code = source_mismatch_code
        # M30: the tenant's active settings version, recorded on each new run.
        self._settings_version = settings_version
        self._history = history
        self._prepare_only = dict(prepare_only or {})
        self._runs = runs
        self._steps = steps
        self._executions = executions
        self._registry = registry
        self._policy = policy
        self._executor = executor
        self._approvals = approvals
        self._planner = planner
        self._reader = reader
        self._audit = audit
        self._telemetry: Telemetry = telemetry or NoopTelemetry()
        self._variables = variables or (lambda run: {})
        self._preparers = dict(preparers or {})
        self._action_variables = dict(action_variables or {})
        self._on_finished = on_finished
        self._settle_finished = settle_finished
        self._clock = clock
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # -- public ---------------------------------------------------------------------------

    def start_run(
        self,
        *,
        tenant_id: str,
        acting_user_id: str,
        roles: tuple[str, ...],
        objective: str,
        profile: str,
        document: str | None = None,
        run_id: str | None = None,
        source_id: str | None = None,
        document_ref: DocumentRef | None = None,
        model_mode: ModelMode | None = None,
    ) -> RunRecord:
        """`source_id` names the record the document was fetched from; the caller (the API
        service) fetched it, so a run never holds text and a source that disagree.
        `model_mode` (M29) is for the scripted demo model only; the API service refuses it for
        any other provider."""
        if document is not None and self._reader is None:
            raise ValueError("a document was provided but no Reader is configured")
        if document_ref is not None and source_id is None:
            raise ValueError("a document reference needs the source it came from")
        run = RunRecord(
            run_id=run_id or str(uuid4()),
            tenant_id=tenant_id,
            acting_user_id=acting_user_id,
            roles=roles,
            objective=objective,
            profile=profile,
            document=document,
            source_id=source_id,
            document_ref=document_ref,
            model_mode=model_mode,
            settings_version=(
                self._settings_version(tenant_id) if self._settings_version is not None else None
            ),
            created_at=self._clock(),
        )
        self._runs.add(run)
        self._audit.record(
            run.run_id,
            "run.created",
            acting_user_id,
            {
                "profile": profile,
                "has_document": document is not None,
                "objective_sha256": sha256_hex(objective.encode("utf-8")),
                # Only runs with a source carry the key, so earlier payloads keep their shape.
                **({"source_id": source_id} if source_id is not None else {}),
                # M37: which document version the run read (ids, hash, marks; never text).
                **({"document_ref": document_ref.model_dump()} if document_ref is not None else {}),
                # M29: only scripted demo runs carry it, so every other payload keeps its shape.
                **({"model_mode": model_mode} if model_mode is not None else {}),
                # M30: the settings version every decision in the run reads.
                **(
                    {"settings_version": run.settings_version}
                    if run.settings_version is not None
                    else {}
                ),
            },
        )
        return run

    def get(self, run_id: str) -> RunRecord:
        return self._runs.get(run_id)

    def advance(self, run_id: str) -> RunRecord:
        lock = self._lock_for(run_id)
        if not lock.acquire(blocking=False):
            # Another driver is already advancing this run; its own release checks for a cancel.
            return self._runs.get(run_id)
        try:
            with contextlib.suppress(StaleRunError):  # another driver settled this run first
                self._advance(run_id)
        except BaseException:
            lock.release()  # a crash: the next advance finishes any cancel on entry
            raise
        return self._release(run_id, lock)

    def _advance(self, run_id: str) -> RunRecord:
        with self._telemetry.span("gawe.run.advance", run_id=run_id) as span:
            run = self._runs.get(run_id)
            reconciled = False
            if run.status not in {RunStatus.CREATED, RunStatus.PLANNING}:
                # Also finish a result whose worker died before step/audit/run bookkeeping.
                reconciled = self._reconcile_pending(run)
            if run.status in {RunStatus.WAITING_VERIFICATION, *_RUN_TERMINAL}:
                if run.status in _RUN_TERMINAL:
                    if run.finalized_at is None:
                        run = self._finalize(run)  # a crash or a deferral left it unfinished
                    elif reconciled:
                        self._notify_finished(run)
                    if self._executor.verification:
                        self._executor.verification.acknowledge(run_id)
                    return run
                run = self._settle(run)
                if run.status is RunStatus.WAITING_VERIFICATION:
                    if self._executor.verification:
                        self._executor.verification.acknowledge(run_id)
                    return run
            if run.cancel_requested_at is not None and run.status in (
                RunStatus.CREATED,
                RunStatus.PLANNING,
            ):
                # D7: a cancel registered before the plan exists is finished by the release,
                # without asking a model for a plan nobody will run (a maintenance-only process
                # has no planner at all).
                return run
            if run.status in (RunStatus.CREATED, RunStatus.PLANNING):
                run = self._plan(run)
            if run.status in (
                RunStatus.RUNNING,
                RunStatus.PAUSED_FOR_APPROVAL,
                RunStatus.WAITING_FOR_PERSON,
            ):
                run = self._execute(run)
            span.set("status", run.status.value)
            if self._executor.verification:
                self._executor.verification.acknowledge(run_id)
            return run

    def cancel(self, run_id: str, *, by: str) -> tuple[RunRecord, CancelOutcome]:
        """Register a cancel, then finish it if no pass holds the run (M39 D7).

        `cancelled` when it finished the cancel (or one already had); `pending` when a pass
        holds the run lock and will finish it on its way out, or a step is still executing;
        `already_finished` when the run had ended before the request, which then records
        nothing."""
        with self._gate.exclusive(run_id):
            before = self._runs.get(run_id)
            run = self.register_cancel(run_id, by=by)
        if run.cancel_requested_at is None:
            return run, "already_finished"
        if before.cancel_requested_at is None:
            self._audit.record(run_id, "run.cancel_requested", by, {})
        lock = self._lock_for(run_id)
        if lock.acquire(blocking=False):
            run = self._release(run_id, lock)
        else:
            run = self._runs.get(run_id)
        return run, cancel_outcome(run)  # `cancelled` only once the run is finished (D7)

    def register_cancel(self, run_id: str, *, by: str) -> RunRecord:
        """Record the cancel request; called holding the gate exclusively. A run that has
        ended, or already has a request, is returned unchanged."""
        run = self._runs.get(run_id)
        if run.status in _RUN_TERMINAL or run.cancel_requested_at is not None:
            return run
        return self._runs.update(run_id, cancel_requested_at=self._clock(), cancel_requested_by=by)

    def _refused(self, run_id: str) -> str | None:
        """Why new work is refused: a registered cancel, or a run-ending failure (D5, D7)."""
        resolver = self._executor.verification
        jobs = resolver.jobs if resolver is not None else None
        return refusal(self._runs, self._steps, jobs)(run_id)

    def _release(self, run_id: str, lock: threading.Lock) -> RunRecord:
        """Every return of an `advance` that took the run lock, and a `cancel` that took it:
        with the gate shared, finish a registered cancel, then release the run lock, then the
        gate. A registration either commits before this takes the gate, and is finished here,
        or waits for it and finds the run lock free."""
        released = False
        try:
            current = self._runs.get(run_id)
            if current.cancel_requested_at is not None and current.status not in _RUN_TERMINAL:
                # Outside the gate: taking a step over may refuse an attempt, an admission.
                try:
                    if current.plan is not None:
                        # A plan persisted before a crash, with some of its steps never created:
                        # create them (idempotent, no IO) so the cancel can fail each one.
                        self._materialize(current)
                    self._take_over_abandoned(current)
                except Exception:  # the sweep tries again; the run lock is released below
                    log.exception("could not take over the steps of run %s", run_id)
            with self._gate.shared(run_id):
                try:
                    run = self._runs.get(run_id)
                    if run.cancel_requested_at is not None and run.status not in _RUN_TERMINAL:
                        self._finish_cancel(run)
                except (StaleRunError, StaleStateError):
                    pass  # another driver moved the run; its own release finishes the cancel
                finally:
                    lock.release()
                    released = True
        finally:
            if not released:  # the gate itself failed: the run lock is still ours to release
                lock.release()
        return self._runs.get(run_id)

    def _finish_cancel(self, run: RunRecord) -> RunRecord:
        """End a run with a registered cancel; called holding the run lock and the gate shared.
        Every step not yet admitted fails `cancelled`. A step still executing leaves the cancel
        pending; steps awaiting read-back go on being read after the run is cancelled."""
        if run.plan is not None:
            # Trusted undo plans exist before their first advance, and a crash while planning
            # can persist a plan before all its steps; cancellation needs every step record to
            # terminate. Materialization is idempotent and performs no IO.
            self._materialize(run)
        current = [self._steps.get(run.run_id, s.id) for s in (run.plan.steps if run.plan else ())]
        if any(s.status in _IN_FLIGHT for s in current):
            return run  # live: the worker's own pass, or the next advance, finishes it
        for step in current:
            self._fail_step(run.run_id, step.step_id, CANCELLED)
        self._approvals.close_for_run(run.run_id, reason="run_cancelled")  # before terminal
        run = self._runs.transition(
            run.run_id,
            expected=run.status,
            to=RunStatus.CANCELLED,
            completed_at=self._clock(),
            document=None,
        )
        self._audit.record(run.run_id, "run.cancelled", run.cancel_requested_by or ACTOR, {})
        self._record_outcome(run)
        return self._finalize(run, closed=True)

    def _take_over_abandoned(self, run: RunRecord) -> None:
        """A cancel finds a step executing with nobody holding the run lock (D7). The lease rule
        decides: within it the worker may be alive and the executor backs off; past it the step
        is taken over as recovery does. A write with an intent is reconciled under the intent's
        own lease; anything else has its open attempt closed `lease_expired`, and the attempt
        the takeover would start is refused by the cancel, failing the step `cancelled`."""
        for planned in run.plan.steps if run.plan else ():
            step = self._steps.get(run.run_id, planned.id)
            if step.status not in _IN_FLIGHT:
                continue
            with contextlib.suppress(StaleStateError, StaleRunError):
                self._run_tool(run, step)

    def _reconcile_pending(self, run: RunRecord) -> bool:
        resolver = self._executor.verification
        if resolver is None:
            return False
        reconciled = False
        # A run-ending refusal already on an intent is applied first (D5): its step fails and
        # ends the run before any sibling's intent is looked at; `refusal` refuses them anyway.
        jobs = sorted(
            resolver.jobs.for_run(run.tenant_id, run.run_id),
            key=lambda j: (j.result or {}).get("code") not in RUN_ENDING,
        )
        for job in jobs:
            if job.kind != READBACK_KIND or job.continued or job.plan_version != run.plan_version:
                continue
            step = self._steps.get(run.run_id, run_target(job).step_id)
            if step.action_hash != job.action_hash:
                continue
            if int(job.payload.get("generation", 0)) != step.authorization_generation:
                continue  # an earlier generation's intent; acknowledge finishes it
            try:
                # An intent proven unsent is admitted again; any other is read back (M39 D2).
                self._executor.reconcile(step)
                reconciled = True
            except ConcurrentExecutionError:
                continue
        return reconciled

    # -- planning -------------------------------------------------------------------------

    def _plan(self, run: RunRecord) -> RunRecord:
        if run.status is RunStatus.CREATED:
            run = self._runs.transition(
                run.run_id, expected=RunStatus.CREATED, to=RunStatus.PLANNING
            )
            self._audit.record(run.run_id, "run.planning", ACTOR, {})
        if run.plan is None and run.profile in self._trusted_plans:
            plan = self._trusted_plans[run.profile](run)
            run = self._runs.update(run.run_id, plan=plan, plan_version=1)
            self._audit.record(
                run.run_id,
                "plan.created",
                ACTOR,
                {
                    "version": 1,
                    "steps": len(plan.steps),
                    "plan_sha256": sha256_hex(canonical_json(plan.model_dump())),
                    "trusted": True,
                },
                once=True,
            )
        if run.plan is None:
            if run.profile == "undo":
                return run  # durable undo-request recovery supplies the trusted plan
            if self._planner is None:
                # A maintenance-only driver never plans; the run stays where it is.
                raise PlanningUnavailableError("this process does not plan runs")
            try:
                with self._telemetry.span("gawe.plan", run_id=run.run_id):
                    findings = self._read(run)
                    result = self._planner.plan(
                        run.objective, findings, context=self._model_context(run)
                    )
            except LLMUnavailableError:
                self._audit.record(run.run_id, "run.planning_deferred", ACTOR, {})
                self._telemetry.count("gawe.plan.attempts", valid=False, first_try=True)
                return self._runs.get(run.run_id)
            except ReaderError:
                return self._finish(run, RunStatus.FAILED, "reading_failed")
            except PlanningError:
                self._telemetry.count("gawe.plan.attempts", valid=False, first_try=False)
                return self._finish(run, RunStatus.FAILED, "planning_failed")
            run = self._runs.update(
                run.run_id, plan=result.plan, plan_version=1, planner_model=result.model
            )
            self._telemetry.count("gawe.plan.attempts", valid=True, first_try=result.attempts == 1)
            self._audit.record(
                run.run_id,
                "llm.plan",
                ACTOR,
                {
                    "model": result.model,
                    "attempts": result.attempts,
                    "request_hashes": list(result.request_hashes),
                    "response_hashes": list(result.response_hashes),
                    "input_tokens": result.input_tokens,
                    "output_tokens": result.output_tokens,
                },
            )
            self._audit.record(
                run.run_id,
                "plan.created",
                ACTOR,
                {
                    "version": 1,
                    "steps": len(result.plan.steps),
                    "plan_sha256": sha256_hex(canonical_json(result.plan.model_dump())),
                },
            )
        self._materialize(run)
        return self._runs.transition(run.run_id, expected=RunStatus.PLANNING, to=RunStatus.RUNNING)

    @staticmethod
    def _model_context(run: RunRecord) -> RequestContext:
        """What a scripted provider needs to know about the run (M29). The document's key is
        taken while the document is still held; it is dropped once read."""
        return RequestContext(
            model_mode=run.model_mode,
            objective_sha256=content_sha256(run.objective),
            document_sha256=content_sha256(run.document) if run.document is not None else None,
        )

    def _read(self, run: RunRecord) -> Findings | None:
        if run.findings is not None and run.findings_schema_id is not None:
            return Findings(run.findings_schema_id, run.findings)
        if run.document is None or self._reader is None:
            return None
        result = self._reader.read(run.document, context=self._model_context(run))
        self._runs.update(
            run.run_id,
            findings=dict(result.findings.data),
            findings_schema_id=result.findings.schema_id,
            document=None,  # the document is not kept once it has been read
        )
        self._audit.record(
            run.run_id,
            "llm.read",
            ACTOR,
            {
                "schema_id": result.findings.schema_id,
                "model": result.model,
                "attempts": result.attempts,
                "request_hash": result.request_hash,
                "response_hash": result.response_hash,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
            },
        )
        return result.findings

    def _materialize(self, run: RunRecord) -> None:
        assert run.plan is not None
        trusted = run.profile == "undo" or run.profile in self._trusted_plans
        for planned in run.plan.steps:
            version = planned.tool_version
            if run.profile == "undo":
                version = version or legacy_restore_version(planned.tool)
            elif version is not None and not trusted:
                raise ValueError("tool version pins require a trusted undo or settings plan")
            manifest = self._registry.get(planned.tool, version)
            if trusted and not manifest.trusted_only:
                raise ValueError("a trusted plan must use a trusted-only tool")
            if manifest.trusted_only and not trusted:
                raise ValueError("only a trusted plan may name a trusted-only tool")
            record = StepRecord(
                run_id=run.run_id,
                step_id=planned.id,
                tool=planned.tool,
                tool_version=manifest.version,
                args_template=dict(planned.args),
                depends_on=planned.depends_on,
            )
            with contextlib.suppress(ValueError):  # already created before a restart
                self._steps.add(record)

    # -- running --------------------------------------------------------------------------

    def _execute(self, run: RunRecord) -> RunRecord:
        if run.status is RunStatus.WAITING_FOR_PERSON:
            if self._still_prepared(run):
                return run  # nothing to do until the person marks it
            run = self._runs.transition(
                run.run_id, expected=RunStatus.WAITING_FOR_PERSON, to=RunStatus.RUNNING
            )
            self._audit.record(run.run_id, "run.resumed", ACTOR, {})
        if run.status is RunStatus.PAUSED_FOR_APPROVAL:
            if not self._can_resume(run):
                return run
            run = self._runs.transition(
                run.run_id, expected=RunStatus.PAUSED_FOR_APPROVAL, to=RunStatus.RUNNING
            )
            self._audit.record(run.run_id, "run.resumed", ACTOR, {})
        assert run.plan is not None
        progress = True
        while progress:
            progress = False
            for planned in run.plan.steps:
                run = self._runs.get(run.run_id)
                step = self._steps.get(run.run_id, planned.id)
                try:
                    if self._step_forward(run, step):
                        progress = True
                except StaleStateError:
                    return self._runs.get(run.run_id)
                if self._steps.get(run.run_id, planned.id).status is StepStatus.AWAITING_READBACK:
                    return self._settle(self._runs.get(run.run_id))
        return self._settle(self._runs.get(run.run_id))

    def _still_prepared(self, run: RunRecord) -> bool:
        assert run.plan is not None
        return any(
            self._steps.get(run.run_id, s.id).status is StepStatus.PREPARED for s in run.plan.steps
        )

    def _can_resume(self, run: RunRecord) -> bool:
        assert run.plan is not None
        for planned in run.plan.steps:
            step = self._steps.get(run.run_id, planned.id)
            if (
                step.tool == "email.send"
                and step.tool_version == "1.0.0"
                and step.status not in STEP_TERMINAL
            ):
                return True
            if step.status in _UNDISPATCHED and self._retired(step):
                return True
            if step.status is StepStatus.AWAITING_APPROVAL:
                if self._approval_state(step) != "pending":
                    return True
            elif step.status in {
                StepStatus.READY,
                StepStatus.POLICY_CHECKED,
                StepStatus.APPROVED,
                *_IN_FLIGHT,
            }:
                return True
        return False

    def _retired(self, step: StepRecord) -> bool:
        try:
            return self._registry.get(step.tool, step.tool_version).retired
        except RegistryError:
            return False

    def _approval_state(self, step: StepRecord) -> str:
        assert step.action_hash is not None
        return self._approvals.state_for(
            run_id=step.run_id, step_id=step.step_id, action_hash=step.action_hash
        ).state

    def _step_forward(self, run: RunRecord, step: StepRecord) -> bool:
        """Advance one step by whatever its status calls for. True if anything changed."""
        status = step.status
        if status not in STEP_TERMINAL:
            try:
                manifest = self._registry.get(step.tool, step.tool_version)
            except RegistryError:
                code = "tool_not_registered"
                if step.tool == "email.send" and step.tool_version == "1.0.0":
                    code = (
                        "legacy_send_reconciliation_required"
                        if status in _IN_FLIGHT
                        else "unsupported_email_version"
                    )
                self._fail_step(run.run_id, step.step_id, code)
                return True
            if manifest.retired and status in _UNDISPATCHED:
                # Registered only to verify earlier dispatches; never relabel or resend.
                self._fail_step(run.run_id, step.step_id, "unsupported_tool_version")
                return True
        if status is StepStatus.PENDING:
            return self._start_step(run, step)
        if status is StepStatus.READY:
            self._evaluate_policy(run, step)
            return True
        if status is StepStatus.POLICY_CHECKED:
            decision = step.policy_decision or run.decisions.get(step.step_id)
            if decision is None:
                self._fail_step(run.run_id, step.step_id, "decision_missing")
                return True
            return self._after_policy(run, step, decision)
        if status is StepStatus.AWAITING_APPROVAL:
            return self._check_approval(run, step)
        if status in {StepStatus.APPROVED, StepStatus.AWAITING_READBACK, *_IN_FLIGHT}:
            return self._run_tool(run, step)
        return False

    def _start_step(self, run: RunRecord, step: StepRecord) -> bool:
        states = [self._steps.get(run.run_id, dep).status for dep in step.depends_on]
        if any(state in _BAD_UPSTREAM for state in states):
            # D5: a step behind one that ended the run fails with the run's reason.
            ended = next(
                (
                    s.error
                    for s in (self._steps.get(run.run_id, d) for d in step.depends_on)
                    if s.status is StepStatus.FAILED and s.error in RUN_ENDING
                ),
                None,
            )
            self._fail_step(run.run_id, step.step_id, ended or "upstream_failed")
            return True
        if not all(state in _DONE for state in states):
            return False
        refused, _ = admit(
            self._gate,
            self._refused,
            run.run_id,
            "step",
            lambda: self._steps.transition(
                run.run_id, step.step_id, expected=StepStatus.PENDING, to=StepStatus.READY
            ),
            step=step.step_id,
        )
        if refused is not None:
            return False  # cancelled (the release finishes it) or ended (settle ends the run)
        self._evaluate_policy(run, self._steps.get(run.run_id, step.step_id))
        return True

    def _evaluate_policy(self, run: RunRecord, step: StepRecord) -> None:
        for value in step.args_template.values():
            if is_ref(value):
                source = str(value[REF_KEY]).partition(".output")[0]
                if self._steps.get(run.run_id, source).status is StepStatus.DONE_BY_PERSON:
                    # A person's action has no output the engine can trust.
                    self._fail_step(run.run_id, step.step_id, "handoff_has_no_output")
                    return
        outputs = {dep: self._executions.load_output(run.run_id, dep) for dep in step.depends_on}
        try:
            resolved = resolve_args(step.args_template, outputs)
        except RefResolutionError:
            self._fail_step(run.run_id, step.step_id, "ref_unresolved")
            return
        argument = self._source_arguments.get(step.tool)
        if (
            run.source_id is not None
            and argument is not None
            and resolved.get(argument) != run.source_id
        ):
            self._fail_step(run.run_id, step.step_id, self._source_mismatch_code)
            return
        manifest = self._registry.get(step.tool, step.tool_version)
        metadata = dict(step.preparation)
        # M39 D4: asked again after an approver's loss; kept through preparation for the floor.
        floor = metadata.get("authority_reapproval")
        if manifest.preparation_required:
            if any(
                Draft202012Validator(manifest.proposal_schema or manifest.input_schema).iter_errors(
                    resolved
                )
            ):
                self._fail_step(run.run_id, step.step_id, "preparation_invalid_proposal")
                return
            try:
                prepared = self._preparers[(step.tool, step.tool_version)](
                    resolved, reapproval=bool(metadata.get("reapproval_required")), run=run
                )
            except PreparationError as exc:
                self._fail_step(run.run_id, step.step_id, str(exc))
                return
            resolved = dict(prepared.args)
            metadata = dict(prepared.metadata)
            if floor is not None:
                metadata["authority_reapproval"] = floor
        subject = self._history.subject(step.tool, resolved) if self._history else None
        hold = (
            self._history.hold(run.tenant_id, step.tool, subject)
            if self._history is not None and subject is not None
            else contextlib.nullcontext()
        )
        # M24: reading history, evaluating and storing the decision happen under one lock per
        # subject, so a second run judging the same subject sees this step in flight.
        with hold:
            action_variables = self._action_variables.get((step.tool, step.tool_version))
            try:
                variables = dict(
                    action_variables(run, resolved) if action_variables else self._variables(run)
                )
            except PreparationError as exc:
                self._fail_step(run.run_id, step.step_id, str(exc))
                return
            read = self._read_history(run, step, resolved)
            if read is not None:
                variables[HISTORY_VARIABLE] = read.variables
                metadata = {**metadata, "history": list(read.shown)}
            ctx = EvaluationContext(
                run_id=run.run_id,
                step_id=step.step_id,
                manifest=manifest,
                resolved_args=resolved,
                acting_user_id=run.acting_user_id,
                user_roles=frozenset(run.roles),
                variables=variables,
                reapproval_role=floor if isinstance(floor, str) and floor else None,
            )
            with self._telemetry.span("gawe.policy.evaluate", step_id=step.step_id, tool=step.tool):
                decision = self._policy.evaluate(ctx)
            checked = self._steps.transition(
                run.run_id,
                step.step_id,
                expected=StepStatus.READY,
                to=StepStatus.POLICY_CHECKED,
                action_hash=decision.action_hash,
                resolved_args=resolved,
                expected_action_hash=step.action_hash,
                preparation=metadata,
                policy_decision=decision,
            )
        run = self._runs.update(run.run_id, decisions={**run.decisions, step.step_id: decision})
        self._telemetry.count("gawe.policy.decision", tool=step.tool, outcome=decision.outcome)
        self._audit.record(
            run.run_id,
            "policy.decided",
            ACTOR,
            decided_payload(decision),
        )
        self._after_policy(run, checked, decision)

    def _read_history(
        self, run: RunRecord, step: StepRecord, resolved: Mapping[str, Any]
    ) -> HistoryRead | None:
        """The step's history, audited by reference; None when the tool declares none or it
        can't be read, which leaves the history variables out so the step denies."""
        if self._history is None or not self._history.declared(step.tool):
            return None
        try:
            read = self._history.read(run, step.step_id, step.tool, resolved)
        except Exception as exc:  # noqa: BLE001 - unreadable history never relaxes a decision
            self._audit.record(
                run.run_id,
                "history.read",
                ACTOR,
                {"step_id": step.step_id, "tool": step.tool, "error": type(exc).__name__},
            )
            return None
        self._audit.record(
            run.run_id, "history.read", ACTOR, read.audit_payload(step.step_id, step.tool)
        )
        return read

    def _after_policy(self, run: RunRecord, step: StepRecord, decision: PolicyDecision) -> bool:
        if decision.outcome == "deny":
            self._steps.transition(
                run.run_id,
                step.step_id,
                expected=StepStatus.POLICY_CHECKED,
                to=StepStatus.DENIED,
                expected_action_hash=step.action_hash,
            )
            self._audit.record(
                run.run_id,
                "step.denied",
                ACTOR,
                {"step_id": step.step_id, "rule_ids": list(decision.rule_ids)},
            )
            self._telemetry.count("gawe.step.outcome", tool=step.tool, status="denied")
            return True
        role = self._prepare_only.get((step.tool, step.tool_version))
        if role is not None:
            return self._hand_off(run, step, decision, role)
        if decision.outcome == "needs_approval":
            assert step.action_hash is not None
            # A voided approval (M39 D3, D4) is asked again, like none at all.
            if self._approval_state(step) in {"none", "voided"}:
                if step.preparation.get("reapproval_required"):
                    self._approvals.close_stale_for_step(run.run_id, step.step_id, step.action_hash)
                try:
                    if not self._request_approval(run, step, decision):
                        return False  # a cancel is registered; the pass's release finishes it
                except ApprovalAlreadyOpenError:  # asked just before a restart
                    pass
            self._steps.transition(
                run.run_id,
                step.step_id,
                expected=StepStatus.POLICY_CHECKED,
                to=StepStatus.AWAITING_APPROVAL,
                expected_action_hash=step.action_hash,
            )
            return True
        return self._run_tool(run, step)

    def _hand_off(
        self, run: RunRecord, step: StepRecord, decision: PolicyDecision, role: str
    ) -> bool:
        """M20: the action is prepared, judged by policy (a deny already returned) and bound into
        its hash, and now waits for a person. It asks no approval and never reaches the executor."""
        self._steps.transition(
            run.run_id,
            step.step_id,
            expected=StepStatus.POLICY_CHECKED,
            to=StepStatus.PREPARED,
            expected_action_hash=step.action_hash,
            handoff=Handoff(role=role),
        )
        self._audit.record(
            run.run_id,
            "handoff.prepared",
            ACTOR,
            {
                "step_id": step.step_id,
                "action_hash": step.action_hash,
                "role": role,
                "policy_outcome": decision.outcome,
            },
        )
        return True

    def mark_handoff(
        self,
        run_id: str,
        step_id: str,
        *,
        user_id: str,
        roles: frozenset[str],
        done: bool,
        action_hash: str,
        reference: str | None = None,
    ) -> StepRecord:
        """A person says whether they carried out a prepared action. Refused (HandoffError, a
        short code) unless they hold its role, aren't the requester, name the current hash and the
        step is still waiting. Once marked, it can't be marked again."""
        with self._lock_for(run_id):
            run = self._runs.get(run_id)
            step = self._steps.get(run_id, step_id)
            if step.status is not StepStatus.PREPARED or step.handoff is None:
                raise HandoffError("not_waiting_for_a_person")
            if step.action_hash != action_hash:
                raise HandoffError("action_hash_mismatch")
            if step.handoff.role not in roles:
                raise HandoffError("role_required")
            if user_id == run.acting_user_id:
                raise HandoffError("requester_cannot_mark")
            try:
                handoff = Handoff(
                    role=step.handoff.role, by=user_id, at=self._clock(), reference=reference
                )
            except ValueError:
                raise HandoffError("reference_invalid") from None
            marked = self._steps.transition(
                run_id,
                step_id,
                expected=StepStatus.PREPARED,
                to=StepStatus.DONE_BY_PERSON if done else StepStatus.NOT_DONE_BY_PERSON,
                expected_action_hash=action_hash,
                handoff=handoff,
            )
            self._audit.record(
                run_id,
                "handoff.done" if done else "handoff.not_done",
                user_id,
                {
                    "step_id": step_id,
                    "action_hash": action_hash,
                    "role": handoff.role,
                    "reference_chars": len(reference or ""),
                },
            )
        return marked

    def _request_approval(self, run: RunRecord, step: StepRecord, decision: PolicyDecision) -> bool:
        """Request an approval as an admission (D7). False when a cancel or the run's end (D5)
        refused it."""
        refused, _ = admit(
            self._gate,
            self._refused,
            run.run_id,
            "approval",
            lambda: self._approvals.request(
                run_id=run.run_id,
                decision=decision,
                requested_by=run.acting_user_id,
                preparation=step.preparation,
                resolved_args=step.resolved_args,
            ),
            step=step.step_id,
        )
        return refused is None

    def _check_approval(self, run: RunRecord, step: StepRecord) -> bool:
        assert step.action_hash is not None
        status = self._approvals.state_for(
            run_id=run.run_id, step_id=step.step_id, action_hash=step.action_hash
        )
        if status.state == "pending":
            return False
        if status.state == "voided":
            # M39 D3, D4: a voided approval (an approver's loss, an ambiguous order) never
            # authorizes; the same decision is asked again, never sent under it.
            decision = step.policy_decision
            if decision is not None and decision.outcome == "needs_approval":
                try:
                    return self._request_approval(run, step, decision)
                except ApprovalAlreadyOpenError:
                    return False
        if status.state == "none" and step.preparation.get("reapproval_required"):
            # A delayed worker may have inserted an obsolete pending request between stores.
            decision = step.policy_decision
            if decision is not None and decision.outcome == "needs_approval":
                self._approvals.close_stale_for_step(run.run_id, step.step_id, step.action_hash)
                try:
                    return self._request_approval(run, step, decision)
                except ApprovalAlreadyOpenError:
                    return False
        if status.record is not None and status.record.decided_at is not None:
            latency = (status.record.decided_at - status.record.requested_at).total_seconds()
            self._telemetry.observe("gawe.approval.latency_seconds", latency, decision=status.state)
        if status.state == "approved":
            self._steps.transition(
                run.run_id,
                step.step_id,
                expected=StepStatus.AWAITING_APPROVAL,
                to=StepStatus.APPROVED,
                expected_action_hash=step.action_hash,
            )
            self._audit.record(run.run_id, "step.approved", ACTOR, {"step_id": step.step_id})
            return self._run_tool(run, self._steps.get(run.run_id, step.step_id))
        if status.state == "rejected":
            self._steps.transition(
                run.run_id,
                step.step_id,
                expected=StepStatus.AWAITING_APPROVAL,
                to=StepStatus.REJECTED,
            )
            self._audit.record(run.run_id, "step.rejected", ACTOR, {"step_id": step.step_id})
            self._telemetry.count("gawe.step.outcome", tool=step.tool, status="rejected")
            return True
        code = "approval_expired" if status.state == "expired" else "approval_missing"
        self._fail_step(run.run_id, step.step_id, code)
        return True

    def _run_tool(self, run: RunRecord, step: StepRecord) -> bool:
        decision = step.policy_decision or run.decisions.get(step.step_id)
        if decision is None:
            self._fail_step(run.run_id, step.step_id, "decision_missing")
            return True
        with self._telemetry.span("gawe.step.execute", step_id=step.step_id, tool=step.tool):
            try:
                outcome = self._executor.execute(run.run_id, step.step_id, decision)
            except ConcurrentExecutionError:
                return False  # another worker owns the step right now
            except ExecutionRefusedError as refusal:
                if self._steps.get(run.run_id, step.step_id).action_hash != step.action_hash:
                    return False
                self._fail_step(run.run_id, step.step_id, f"refused_{refusal}")
                return True
        verification_ran = outcome.status is StepStatus.SUCCEEDED or str(outcome.error).startswith(
            "verification_failed"
        )
        if verification_ran:
            self._telemetry.count("gawe.verification", ok=outcome.status is StepStatus.SUCCEEDED)
        self._telemetry.count("gawe.step.outcome", tool=step.tool, status=outcome.status.value)
        return outcome.status != step.status

    def _fail_step(self, run_id: str, step_id: str, code: str) -> None:
        for _ in range(3):
            step = self._steps.get(run_id, step_id)
            if step.status in {*STEP_TERMINAL, StepStatus.AWAITING_READBACK}:
                return
            try:
                self._steps.transition(
                    run_id, step_id, expected=step.status, to=StepStatus.FAILED, error=code
                )
            except StaleStateError:
                continue
            self._audit.record(run_id, "step.failed", ACTOR, {"step_id": step_id, "error": code})
            self._telemetry.count("gawe.step.outcome", tool=step.tool, status="failed")
            return

    # -- finishing ------------------------------------------------------------------------

    def _settle(self, run: RunRecord) -> RunRecord:
        run = self._runs.get(run.run_id)
        if run.status in _RUN_TERMINAL:
            return run
        assert run.plan is not None
        steps = [self._steps.get(run.run_id, s.id) for s in run.plan.steps]
        statuses = {s.status for s in steps}
        if statuses & _IN_FLIGHT:
            return run  # another worker is mid-execution; check back later
        if statuses & {StepStatus.DENIED, StepStatus.REJECTED, StepStatus.NOT_DONE_BY_PERSON}:
            if StepStatus.DENIED in statuses:
                code = "policy_denied"
            elif StepStatus.REJECTED in statuses:
                code = "approval_rejected"
            else:
                code = "handoff_not_done"  # a person chose not to do it, like a rejection
            return self._finish(run, RunStatus.DENIED, code)
        ending = next(
            (s.error for s in steps if s.status is StepStatus.FAILED and s.error in RUN_ENDING),
            None,
        )
        if ending is not None:
            # M39 D5: a requester's loss, or not knowing, ends the run. Its open approvals are
            # closed first (D7's order), then the rest of its steps fail with the same code;
            # steps already sent keep reconciling.
            return self._finish(run, RunStatus.FAILED, ending, remaining=ending, close=ending)
        if StepStatus.VERIFICATION_UNKNOWN in statuses:
            return self._finish(run, RunStatus.UNKNOWN, "verification_unknown")
        if statuses & {StepStatus.FAILED, StepStatus.VERIFICATION_BLOCKED}:
            return self._finish(run, RunStatus.FAILED, "step_failed")
        if statuses <= _DONE:
            return self._finish(run, RunStatus.COMPLETED, None)
        if StepStatus.AWAITING_READBACK in statuses:
            if run.status is not RunStatus.WAITING_VERIFICATION:
                run = self._runs.transition(
                    run.run_id, expected=run.status, to=RunStatus.WAITING_VERIFICATION
                )
                self._audit.record(run.run_id, "run.waiting_verification", ACTOR, {})
            return run
        if run.status is RunStatus.WAITING_VERIFICATION:
            run = self._runs.transition(run.run_id, expected=run.status, to=RunStatus.RUNNING)
        awaiting = [s.step_id for s in steps if s.status is StepStatus.AWAITING_APPROVAL]
        if awaiting and run.status is RunStatus.RUNNING:
            run = self._runs.transition(
                run.run_id, expected=RunStatus.RUNNING, to=RunStatus.PAUSED_FOR_APPROVAL
            )
            self._audit.record(run.run_id, "run.paused", ACTOR, {"awaiting": awaiting})
            return run
        prepared = [s.step_id for s in steps if s.status is StepStatus.PREPARED]
        if prepared and run.status is RunStatus.RUNNING:
            run = self._runs.transition(
                run.run_id, expected=RunStatus.RUNNING, to=RunStatus.WAITING_FOR_PERSON
            )
            self._audit.record(run.run_id, "run.waiting_for_person", ACTOR, {"prepared": prepared})
        return run

    def _finish(
        self,
        run: RunRecord,
        to: RunStatus,
        error: str | None,
        *,
        remaining: str = "run_terminated",
        close: str | None = None,
    ) -> RunRecord:
        """Every transition into a terminal status (M39 D7), under the gate shared: a
        registered cancel ends the run `cancelled` instead, each step reported by its own
        state; otherwise the steps left fail with `remaining`, then the run ends. `close`
        closes the run's open approvals first, with that reason."""
        with self._gate.shared(run.run_id):
            current = self._runs.get(run.run_id)
            if current.status in _RUN_TERMINAL:
                return current
            if current.cancel_requested_at is not None:
                return self._finish_cancel(current)
            if close is not None:
                self._approvals.close_for_run(run.run_id, reason=close)
            for planned in current.plan.steps if current.plan else ():
                if self._steps.get(run.run_id, planned.id).status not in STEP_TERMINAL:
                    self._fail_step(run.run_id, planned.id, remaining)
            return self._terminal(current, to, error)

    def _terminal(self, current: RunRecord, to: RunStatus, error: str | None) -> RunRecord:
        run = current
        # D7's order: no crash can leave a terminal run with an approval still open.
        self._approvals.close_for_run(run.run_id, reason=f"run_{to.value}")
        finished = self._runs.transition(
            run.run_id,
            expected=current.status,
            to=to,
            error=error,
            completed_at=self._clock(),
            document=None,  # a finished run keeps no raw document
        )
        self._audit.record(run.run_id, f"run.{to.value}", ACTOR, {"error": error})
        self._record_outcome(finished)
        return self._finalize(finished, closed=True)

    def _finalize(self, run: RunRecord, *, closed: bool = False) -> RunRecord:
        """Finish a terminal run (D7, requirement 2): close any approval still open and record
        any closure's lost audit event, run the required bookkeeping, then set `finalized_at`
        last. A failing or deferring hook leaves the mark unset for the sweep to retry. Every
        part is idempotent. Anchoring follows the mark, best-effort, so a run is anchored once."""
        assert run.status in _RUN_TERMINAL
        if run.finalized_at is not None:
            return run
        if not closed:
            self._approvals.close_for_run(run.run_id, reason=f"run_{run.status.value}")
        settled = True
        if self._settle_finished is not None:
            try:
                settled = self._settle_finished(run)
            except Exception:  # required: the run stays unfinished and the sweep tries again
                log.exception("completion bookkeeping failed for run %s", run.run_id)
                return run
        if not settled:
            return run  # deferred: whatever settles it finishes the run, anchoring then
        run = self._runs.update(run.run_id, finalized_at=self._clock())
        self._notify_finished(run)
        return run

    def _notify_finished(self, run: RunRecord) -> None:
        if self._on_finished is None:
            return
        try:
            self._on_finished(run)
        except Exception:  # anchoring is evidence about the run, never a reason to fail it
            log.exception("on_finished hook failed for run %s", run.run_id)

    def _record_outcome(self, run: RunRecord) -> None:
        self._telemetry.count("gawe.run.outcome", status=run.status.value)
        if run.completed_at is not None:
            elapsed = (run.completed_at - run.created_at).total_seconds()
            self._telemetry.observe("gawe.run.duration_seconds", elapsed, status=run.status.value)

    def _lock_for(self, run_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(run_key(run_id), threading.Lock())
