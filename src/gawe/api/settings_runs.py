"""A settings change is a governed run (M30, D1 and D2).

An admin proposes new values for one app's settings. The proposal is stored as a new version
naming the version it replaces, and a run with the `settings` profile is started for it. The
server writes that run's plan: one step, `gawe.settings.apply`, a trusted-only tool no model plan
can name. The step goes through policy like any other: the built-in rule sends it to a
`security_admin`, who can't be the proposer, and the approval binds the action hash, which covers
the values' hash and the base version. Applying activates the version only if its base is still
active (a conditional write); the read-back reads the stored version. When the run ends, the
proposal is settled: active if the step succeeded, `superseded` if another change got there
first, `rejected` otherwise (rejected, expired, cancelled, denied).
"""

import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from gawe.api.auth import Identity
from gawe.api.errors import BadRequestError, ForbiddenError
from gawe.connectors.base import ConnectorError
from gawe.core.approvals import ApprovalStore, latest_request
from gawe.core.authority import AuthorityCheck
from gawe.core.executor import ToolCall, ToolImplementation
from gawe.core.governed import DISPATCH_FENCED, FENCE_REQUIRED, NOT_APPLIED
from gawe.core.models import Plan, PlanStep, ToolManifest
from gawe.core.preparation import PreparationError, PreparedAction
from gawe.core.readback import ReadbackResult
from gawe.core.records import StepNotFoundError, StepStore
from gawe.core.refusals import GOVERNED_REFUSALS
from gawe.core.runs import RunNotFoundError, RunRecord, RunStore
from gawe.core.settings_versions import (
    SettingsConflictError,
    SettingsVersion,
    SettingsVersionStore,
)
from gawe.core.statemachine import RUN_TERMINAL, StepStatus
from gawe.core.tenant_settings import TenantSettings

PROFILE = "settings"
TOOL = "gawe.settings.apply"
VERSION = "1.0.0"
STEP_ID = "apply"
PROPOSER_ROLE = "admin"
APPROVER_ROLE = "security_admin"
BUILTIN_RULES = Path(__file__).resolve().parents[1] / "core" / "policy" / "builtin.yaml"
WRITE = "gawe.settings"
SCOPE = "settings:apply"
ORPHAN_AGE = timedelta(minutes=5)
_NAMESPACE = uuid.UUID("6d2c2f0e-6a7e-4f2b-9a3e-3b0c1e5d7a30")

_PLAN_ARGS: dict[str, Any] = {
    "app": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,63}$"},
    "version": {"type": "integer", "minimum": 2},
    "base_version": {"type": "integer", "minimum": 1},
    "settings_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
}
_REQUIRED = ["app", "version", "base_version", "settings_sha256"]
MANIFEST = ToolManifest(
    name=TOOL,
    version=VERSION,
    trusted_only=True,
    description="Apply an approved version of the company's settings.",
    writes=(WRITE,),
    preparation_required=True,
    proposal_schema={
        "type": "object",
        "properties": _PLAN_ARGS,
        "required": _REQUIRED,
        "additionalProperties": False,
    },
    input_schema={
        "type": "object",
        "properties": {**_PLAN_ARGS, "tenant_id": {"type": "string", "minLength": 1}},
        "required": [*_REQUIRED, "tenant_id"],
        "additionalProperties": False,
    },
    field_classes={name: "typed" for name in [*_REQUIRED, "tenant_id"]},
    output_schema={
        "type": "object",
        "properties": {
            "app": {"type": "string"},
            "version": {"type": "integer"},
            "state": {"enum": ["active"]},
            "settings_sha256": {"type": "string"},
        },
        "required": ["app", "version", "state", "settings_sha256"],
    },
    side_effect_class="write",
    risk_tier="high",
    required_roles=(PROPOSER_ROLE,),
)
# The settings store activates by compare-and-set on the base version, under the proposal's key,
# and is the system of record for what it activated.
GUARANTEES = frozenset({"idempotent_by_key", "authoritative_readback", "conditional_write"})


def settings_run_id(tenant_id: str, app: str, version: int) -> str:
    """One run per proposal, so a retried request finds the same run."""
    return str(uuid.uuid5(_NAMESPACE, f"{tenant_id}:{app}:{version}"))


class SettingsRefused(BadRequestError):
    """The proposal can't be made. `errors` lists the fields that fail the app's schema."""

    code = "settings_invalid"

    def __init__(self, message: str, errors: list[dict[str, str]] | None = None) -> None:
        super().__init__(message)
        self.errors = errors or []
        self.details = self.errors or None


class SettingsChanges:
    """The settings tool for one app, and its runs."""

    def __init__(
        self,
        settings: TenantSettings,
        store: SettingsVersionStore,
        approvals: ApprovalStore,
        steps: StepStore,
        clock: Callable[[], datetime],
        runs: RunStore | None = None,
    ) -> None:
        self.settings, self.store, self.approvals, self.steps = settings, store, approvals, steps
        self.runs = runs
        self.clock = clock
        # The dry run (S3), set by the engine once policy is built; a proposal saves its result.
        self.dry_run: Callable[[str, Mapping[str, Any]], dict[str, Any]] | None = None
        # M39 D6: who still holds authority, read again inside the activation's locks. None
        # (nobody signs in) checks the approval only.
        self.authority: AuthorityCheck | None = None

    # -- the bundle's parts -------------------------------------------------------------------

    def tool(self) -> ToolImplementation:
        def apply(args: Mapping[str, Any], call: ToolCall) -> Mapping[str, Any]:
            proposal = self._proposal(args)
            if proposal is None:
                raise ConnectorError("settings_not_found")
            if call.fence is None:
                raise ConnectorError(FENCE_REQUIRED)
            try:
                active = self.store.activate(
                    args["tenant_id"],
                    args["app"],
                    args["version"],
                    fence=call.fence,
                    clock=self.clock,
                    authorize=lambda: self._authorize(call),
                )
            except SettingsConflictError as exc:
                if exc.code == "base_moved":
                    raise ConnectorError("record_changed") from exc
                if exc.code == DISPATCH_FENCED or exc.code in GOVERNED_REFUSALS:
                    raise ConnectorError(exc.code) from exc
                raise ConnectorError(f"settings_{exc.code}") from exc
            return {
                "app": active.app,
                "version": active.version,
                "state": "active",
                "settings_sha256": active.settings_sha256,
            }

        return apply

    def preparer(self) -> Any:
        def prepare(
            args: Mapping[str, Any], *, reapproval: bool, run: RunRecord | None = None
        ) -> PreparedAction:
            if run is None or run.profile != PROFILE:
                raise PreparationError("settings_run_required")
            if args.get("app") != self.settings.app:
                raise PreparationError("settings_app_mismatch")
            proposal = self.store.get(run.tenant_id, args["app"], args["version"])
            if (
                proposal is None
                or proposal.settings_sha256 != args["settings_sha256"]
                or proposal.base_version != args["base_version"]
                or proposal.run_id not in (None, run.run_id)
            ):
                raise PreparationError("settings_proposal_mismatch")
            base = self.store.get(run.tenant_id, args["app"], args["base_version"])
            assert base is not None
            return PreparedAction(
                args={**args, "tenant_id": run.tenant_id},
                metadata={
                    "settings_change": {
                        "app": proposal.app,
                        "version": proposal.version,
                        "base_version": base.version,
                        "was": base.settings,
                        "now": proposal.settings,
                        "dry_run": proposal.dry_run,
                    }
                },
            )

        return prepare

    def readback(self) -> Any:
        def read(_key: str, args: Mapping[str, Any], _now: datetime, /) -> ReadbackResult:
            expected = {
                "version": args["version"],
                "applied": True,
                "settings_sha256": args["settings_sha256"],
            }
            # Under the tenant lock: an activation that held it has committed or rolled back,
            # and once recovery owns the intent no earlier worker's activation can commit (D6).
            found = self.store.read_locked(args["tenant_id"], args["app"], args["version"])
            if found is None:
                return ReadbackResult("unavailable", expected=expected)
            if found.state == "proposed":
                observed = {
                    "version": found.version,
                    "applied": False,
                    "settings_sha256": found.settings_sha256,
                }
                return ReadbackResult(
                    "disagreement", expected=expected, observed=observed, code=NOT_APPLIED
                )
            # Retired means it was active and a later change replaced it: the write happened.
            observed = {
                "version": found.version,
                "applied": found.state in {"active", "retired"},
                "settings_sha256": found.settings_sha256,
            }
            if observed == expected:
                # The activation's own output, rebuilt from the target, for a reply lost in a
                # crash after the commit; the people adapter does the same (D6).
                output = {
                    "app": found.app,
                    "version": found.version,
                    "state": "active",
                    "settings_sha256": found.settings_sha256,
                }
                return ReadbackResult(
                    "agreement",
                    expected=expected,
                    observed=observed,
                    output=output,
                    code="readback_agreed",
                )
            return ReadbackResult("disagreement", expected=expected, observed=observed)

        return read

    def _proposal(self, args: Mapping[str, Any]) -> SettingsVersion | None:
        return self.store.get(args["tenant_id"], args["app"], args["version"])

    def _authorize(self, call: ToolCall) -> tuple[str | None, str]:
        """Inside the activation's locks (D6): the latest request for the action, approved and
        not voided, and both people read again, by D1's precedence. Returns the refusal code
        or None, and who approved."""
        assert call.fence is not None
        latest = latest_request(
            self.approvals.for_step(call.run_id, call.step_id), call.fence.action_hash
        )
        if (
            latest is None
            or latest.decision != "approved"
            or latest.voided_at is not None
            or not latest.decided_by
        ):
            raise SettingsConflictError("not_approved", "the latest request isn't approved")
        if self.authority is not None and self.runs is not None:
            refused = self.authority.refusal(
                self.runs.get(call.run_id),
                tool=TOOL,
                required_roles=frozenset(MANIFEST.required_roles),
                approval=latest,
            )
            if refused is not None:
                return refused.code, latest.decided_by
        return None, latest.decided_by

    # -- runs ---------------------------------------------------------------------------------

    def _proposal_of(self, run: RunRecord) -> SettingsVersion | None:
        """The proposal a settings run applies: its run id is derived from the proposal."""
        return next(
            (
                v
                for v in self.store.history(run.tenant_id, self.settings.app)
                if v.base_version is not None
                and settings_run_id(v.tenant_id, v.app, v.version) == run.run_id
            ),
            None,
        )

    def plan_for(self, run: RunRecord) -> Plan:
        """The server-written plan of a settings run, from its stored proposal."""
        proposal = self._proposal_of(run)
        if proposal is None or proposal.base_version is None:
            raise ValueError("a settings run has no proposal")
        if proposal.run_id is None:  # a crash between starting the run and recording it
            self.store.record_run(run.tenant_id, proposal.app, proposal.version, run.run_id)
        return Plan(
            steps=(
                PlanStep(
                    id=STEP_ID,
                    tool=TOOL,
                    tool_version=VERSION,
                    args={
                        "app": proposal.app,
                        "version": proposal.version,
                        "base_version": proposal.base_version,
                        "settings_sha256": proposal.settings_sha256,
                    },
                ),
            )
        )

    def propose(
        self,
        who: Identity,
        values: Mapping[str, Any],
        start_run: Callable[..., RunRecord],
        *,
        dry_run: Mapping[str, Any] | None = None,
    ) -> tuple[SettingsVersion, RunRecord]:
        """Store a proposal and start its run. Values that fail the app's schema are refused
        with the fields that fail, and nothing is stored."""
        if PROPOSER_ROLE not in who.roles:
            raise ForbiddenError("only an admin can propose a settings change")
        if not isinstance(values, Mapping):
            raise SettingsRefused("settings must be an object")
        errors = self.settings.errors(values)
        if errors:
            raise SettingsRefused("the settings don't fit the app's schema", errors)
        base = self.settings.active_version(who.tenant_id)
        if base is None:
            raise SettingsRefused("this deployment keeps no settings versions")
        if dict(values) == self.settings.version_values(who.tenant_id, base):
            raise SettingsRefused("the settings are the same as the active version")
        if dry_run is None and self.dry_run is not None:
            dry_run = self.dry_run(who.tenant_id, values)
        proposal = self.store.propose(
            who.tenant_id,
            self.settings.app,
            values,
            base_version=base,
            proposed_by=who.user_id,
            dry_run=dry_run,
            now=self.clock(),
        )
        run = start_run(
            tenant_id=who.tenant_id,
            acting_user_id=who.user_id,
            roles=tuple(sorted(who.roles)),
            objective=f"Apply {proposal.app} settings version {proposal.version}",
            profile=PROFILE,
            run_id=settings_run_id(who.tenant_id, proposal.app, proposal.version),
        )
        proposal = self.store.record_run(who.tenant_id, proposal.app, proposal.version, run.run_id)
        return proposal, run

    def recover(self, *, older_than: timedelta = ORPHAN_AGE) -> list[SettingsVersion]:
        """At startup: a proposal stored but never given its run (a crash between the two) is
        repaired if its run exists and rejected if not; the admin proposes again. Only proposals
        older than `older_than`, so one another process is still starting isn't touched."""
        settled = []
        for proposal in self.store.orphans(self.settings.app, before=self.clock() - older_than):
            run_id = settings_run_id(proposal.tenant_id, proposal.app, proposal.version)
            try:
                if self.runs is not None:
                    self.runs.get(run_id)
                    self.store.record_run(
                        proposal.tenant_id, proposal.app, proposal.version, run_id
                    )
                    continue
            except RunNotFoundError:
                pass
            settled.append(
                self.store.settle(
                    proposal.tenant_id,
                    proposal.app,
                    proposal.version,
                    "rejected",
                    decided_by=None,
                    now=self.clock(),
                )
            )
        return settled

    def finished(self, run: RunRecord) -> bool:
        """Settle the run's proposal when the run ends. True once settled or nothing to settle;
        False while the activation is still being read back (M39 D7), so the run isn't marked
        finished before its outcome is known."""
        if run.profile != PROFILE or run.status not in RUN_TERMINAL:
            return True
        proposal = self._proposal_of(run)
        if proposal is None or proposal.state != "proposed":
            return True
        try:
            step = self.steps.get(run.run_id, STEP_ID)
        except StepNotFoundError:
            step = None
        if step is not None and step.status is StepStatus.SUCCEEDED:
            return True  # applied: activation already made it active
        if step is not None and step.status is StepStatus.AWAITING_READBACK:
            return False  # sent; its read-back decides, and finishes the run then
        state = "superseded" if step is not None and step.error == "record_changed" else "rejected"
        decided_by = None
        if step is not None:
            decided = [
                r for r in self.approvals.for_step(run.run_id, STEP_ID) if r.decision == "rejected"
            ]
            decided_by = decided[-1].decided_by if decided else None
        self.store.settle(
            run.tenant_id,
            proposal.app,
            proposal.version,
            state,  # type: ignore[arg-type]
            decided_by=decided_by,
            now=self.clock(),
        )
        return True
