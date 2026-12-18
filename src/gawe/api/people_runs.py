"""A people change that adds anything is a governed run (M33, D1 and D2).

An admin proposes a change to a person: an invite, roles added or removed, a disable or an
enable. The change is recorded first (`people_changes`, with its base revision and a run id
derived from its id), then:
- if it only removes roles or disables someone, it is applied in the request, through the same
  database function, without a run;
- otherwise a run with the `people` profile is started under the derived id. The server writes
  its plan: one step, `gawe.people.apply`, a trusted-only tool no model plan can name. The
  built-in rule sends it to a `security_admin`, who can be neither the proposer nor the person
  changed, and the approval binds the action hash, which covers the change's id and values.
  Applying calls `apply_people_change`, which checks all of that again, with the decider as
  they were when they decided; the read-back reads the change row, never the person.

When the run ends, the change is settled from how it ended (D7). The sweep settles what no run
drives: orphans, approvals that expired while the run waited, and runs that ended unsettled.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from gawe.api.auth import Identity
from gawe.api.errors import ForbiddenError
from gawe.auth.people_changes import (
    APPROVER_ROLE,
    PROPOSER_ROLE,
    ChangeRequest,
    PeopleChange,
    PeopleChangeRefused,
)
from gawe.connectors.base import ConnectorError
from gawe.core.approvals import ApprovalRecord
from gawe.core.audit import AuditLog
from gawe.core.executor import ToolCall, ToolImplementation
from gawe.core.governed import FENCE_REQUIRED, NOT_APPLIED
from gawe.core.models import Plan, PlanStep, ToolManifest
from gawe.core.policy.rules import Rule
from gawe.core.preparation import PreparationError, PreparedAction
from gawe.core.readback import ReadbackResult
from gawe.core.records import StepNotFoundError, StepStore
from gawe.core.runs import RunRecord
from gawe.core.statemachine import RUN_TERMINAL, RunStatus, StepStatus

if TYPE_CHECKING:
    from gawe.db.people_changes_store import PostgresPeopleChanges

PROFILE = "people"
TOOL = "gawe.people.apply"
VERSION = "1.0.0"
STEP_ID = "apply"
BUILTIN_RULES = Path(__file__).resolve().parents[1] / "core" / "policy" / "builtin.yaml"
WRITE = "gawe.people"
SCOPE = "people:apply"
ORPHAN_AGE = timedelta(minutes=5)
ACTOR = "gawe"

# The apply codes that mean the person moved: the change is superseded, not refused (D7).
SUPERSEDED = frozenset({"person_changed"})

_ROLES = {
    "type": "array",
    "items": {"type": "string", "pattern": r"^[a-z][a-z0-9_]{0,63}$"},
    "maxItems": 64,
}
_PLAN_ARGS: dict[str, Any] = {
    "change_id": {"type": "string", "format": "uuid"},
    "kind": {"enum": ["invite", "roles", "disable", "enable"]},
    "subject": {"type": ["string", "null"]},
    "roles_added": _ROLES,
    "roles_removed": _ROLES,
    "base_revision": {"type": ["integer", "null"], "minimum": 0},
}
_REQUIRED = list(_PLAN_ARGS)
MANIFEST = ToolManifest(
    name=TOOL,
    version=VERSION,
    trusted_only=True,
    description="Apply an approved change to a person's access.",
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
            "change_id": {"type": "string"},
            "state": {"enum": ["applied"]},
            # The person's revision after the apply. Only the live reply has it: the change row
            # doesn't keep it, so a reply recovered by read-back leaves it out.
            "revision": {"type": "integer"},
        },
        "required": ["change_id", "state"],
    },
    side_effect_class="write",
    risk_tier="high",
    required_roles=(PROPOSER_ROLE,),
)
# The function applies under the change's own id at most once (`already_applied`), only if the
# person is still at the change's base revision, and the change row is the system of record.
GUARANTEES = frozenset({"idempotent_by_key", "authoritative_readback", "conditional_write"})


def plan_args(change: PeopleChange) -> dict[str, Any]:
    """What the step carries, and so what the action hash covers: the change's id and values.
    No email or name: those stay in the change row and the approval's preparation."""
    return {
        "change_id": change.id,
        "kind": change.kind,
        "subject": change.subject,
        "roles_added": list(change.roles_added),
        "roles_removed": list(change.roles_removed),
        "base_revision": change.base_revision,
    }


def _values(change: PeopleChange) -> dict[str, Any]:
    return {k: v for k, v in plan_args(change).items() if k != "change_id"}


def _audit_payload(change: PeopleChange) -> dict[str, Any]:
    """Ids, kinds and role names; never an email or a name."""
    return {
        "change_id": change.id,
        "kind": change.kind,
        "subject": change.subject,
        "roles_added": list(change.roles_added),
        "roles_removed": list(change.roles_removed),
    }


@dataclass(frozen=True)
class RoleUse:
    """What holding a role lets a person do, by the rules and tools loaded now (D8's preview)."""

    approves: tuple[tuple[str, str], ...] = ()  # (rule id, the rule's reason)
    requires: tuple[str, ...] = ()  # tools that need the role to run
    marks_done: tuple[str, ...] = ()  # prepare-only tools the role marks done


def role_uses(
    rules: Iterable[Rule],
    manifests: Iterable[ToolManifest],
    prepare_only: Mapping[tuple[str, str], str],
) -> dict[str, RoleUse]:
    """Each role something checks, and where: the same sources as `known_roles`, kept apart."""
    approves: dict[str, set[tuple[str, str]]] = {}
    requires: dict[str, set[str]] = {}
    marks: dict[str, set[str]] = {}
    for rule in rules:
        if rule.approver_role:
            approves.setdefault(rule.approver_role, set()).add((rule.id, rule.reason))
    for manifest in manifests:
        for role in manifest.required_roles:
            requires.setdefault(role, set()).add(manifest.name)
    for (tool, _version), role in prepare_only.items():
        marks.setdefault(role, set()).add(tool)
    return {
        role: RoleUse(
            approves=tuple(sorted(approves.get(role, ()))),
            requires=tuple(sorted(requires.get(role, ()))),
            marks_done=tuple(sorted(marks.get(role, ()))),
        )
        for role in sorted(set(approves) | set(requires) | set(marks))
    }


class PeopleRuns:
    """The people tool and its runs (Postgres only: people changes exist in OIDC mode, D9)."""

    def __init__(
        self,
        store: "PostgresPeopleChanges",
        steps: StepStore,
        audit: AuditLog,
        clock: Callable[[], datetime],
    ) -> None:
        self.store, self.steps, self.audit, self.clock = store, steps, audit, clock
        # Set at startup from the loaded rules and tools (wiring), for the proposal preview.
        self.uses: Mapping[str, RoleUse] = {}

    def preview(self, change: PeopleChange, before: frozenset[str]) -> dict[str, Any]:
        """D8: the person's roles before and after, what each added role lets them do, and
        whether the change makes them someone who reads every run in the tenant (every active
        person does: an invite or an enable)."""
        after = (before | set(change.roles_added)) - set(change.roles_removed)
        return {
            "roles_before": sorted(before),
            "roles_after": sorted(after),
            "added_role_uses": {
                role: self.uses.get(role, RoleUse()) for role in sorted(change.roles_added)
            },
            "reads_every_run": change.kind in ("invite", "enable"),
        }

    # -- the bundle's parts -------------------------------------------------------------------

    def tool(self) -> ToolImplementation:
        def apply(args: Mapping[str, Any], call: ToolCall) -> Mapping[str, Any]:
            if call.fence is None:
                raise ConnectorError(FENCE_REQUIRED)
            try:
                revision = self.store.apply(args["change_id"], fence=call.fence, clock=self.clock)
            except PeopleChangeRefused as exc:
                # The function's transaction rolled back: nothing was applied.
                raise ConnectorError(exc.code) from exc
            return {"change_id": args["change_id"], "state": "applied", "revision": revision}

        return apply

    def preparer(self) -> Any:
        def prepare(
            args: Mapping[str, Any], *, reapproval: bool, run: RunRecord | None = None
        ) -> PreparedAction:
            if run is None or run.profile != PROFILE:
                raise PreparationError("people_run_required")
            change = self.store.get(run.tenant_id, str(args.get("change_id")))
            if (
                change is None
                or change.run_id != run.run_id
                or _values(change) != {k: v for k, v in args.items() if k != "change_id"}
            ):
                raise PreparationError("people_change_mismatch")
            if change.state == "applied":
                raise PreparationError("already_applied")
            if change.state != "proposed":
                raise PreparationError("not_proposed")
            members = {m.user_id: m for m in self.store.members(run.tenant_id)}
            # Refuse early with the function's own code if the base no longer holds.
            if change.subject is None:
                if change.email is not None and any(
                    m.email is not None and m.email.lower() == change.email.lower()
                    for m in members.values()
                ):
                    raise PreparationError("person_changed")
                before: list[str] = []
                email, name = change.email, change.display_name
            else:
                person = members.get(change.subject)
                if person is None or person.revision != change.base_revision:
                    raise PreparationError("person_changed")
                before = sorted(person.roles)
                # The approver sees who this is (M36): a change to an existing person doesn't
                # record their email, so it comes from the person, unchanged since the proposal.
                email, name = person.email, person.display_name
            after = sorted((set(before) | set(change.roles_added)) - set(change.roles_removed))
            return PreparedAction(
                args={**args, "tenant_id": run.tenant_id},
                metadata={
                    "people_change": {
                        "change_id": change.id,
                        "kind": change.kind,
                        "subject": change.subject,
                        "email": email,
                        "display_name": name,
                        "proposed_by": change.proposed_by,
                        "roles_before": before,
                        "roles_after": after,
                        "roles_added": list(change.roles_added),
                        "roles_removed": list(change.roles_removed),
                    }
                },
            )

        return prepare

    def readback(self) -> Any:
        def read(_key: str, args: Mapping[str, Any], _now: datetime, /) -> ReadbackResult:
            change_id = str(args["change_id"])
            run_id = self._run_of(args)
            expected = {
                "state": "applied",
                "through_run": run_id,
                **{k: v for k, v in args.items() if k not in ("change_id", "tenant_id")},
            }
            # Under the tenant lock: an apply that held it has committed or rolled back, and
            # once recovery owns the intent no earlier worker's apply passes its fence (D6).
            change = self.store.get(str(args["tenant_id"]), change_id, locked=True)
            if change is None:
                return ReadbackResult("unavailable", expected=expected)
            values = _values(change)
            facts: dict[str, Any] = {}
            if change.kind == "invite" and args.get("subject") is None:
                # A new invite has no subject until the function creates the person and records
                # them on the change: who it created is a fact, not something approved.
                facts = {"subject": values["subject"]}
                values["subject"] = None
            observed = {
                "state": change.state,
                "through_run": self.store.applied_through(change_id),
                **values,
            }
            if observed == expected:
                return ReadbackResult(
                    "agreement",
                    expected=expected,
                    observed=observed,
                    output={"change_id": change_id, "state": "applied"},
                    facts=facts,
                    code="readback_agreed",
                )
            if change.state == "proposed":
                # Read under the lock after the takeover: proof it wasn't applied (D6).
                return ReadbackResult(
                    "disagreement", expected=expected, observed=observed, code=NOT_APPLIED
                )
            # Applied through another step or approval, or settled: a disagreement.
            return ReadbackResult("disagreement", expected=expected, observed=observed)

        return read

    def _run_of(self, args: Mapping[str, Any]) -> str | None:
        change = self.store.get(str(args["tenant_id"]), str(args["change_id"]))
        return None if change is None else change.run_id

    def subject_of(self, record: ApprovalRecord) -> str | None:
        """Who a people approval would change, so `ApprovalService.decide` refuses them (D3).
        None for anything else, and for a new invite (nobody to be yet)."""
        args = record.resolved_args
        if "change_id" not in args or "tenant_id" not in args:
            return None
        try:
            step = self.steps.get(record.run_id, record.step_id)
        except StepNotFoundError:
            return None
        if step.tool != TOOL:
            return None
        change = self.store.get(str(args["tenant_id"]), str(args["change_id"]))
        return None if change is None else change.subject

    # -- runs ---------------------------------------------------------------------------------

    def plan_for(self, run: RunRecord) -> Plan:
        """The server-written plan of a people run, from its recorded change."""
        change = self.store.by_run(run.tenant_id, run.run_id)
        if change is None:
            raise ValueError("a people run has no change")
        return Plan(
            steps=(PlanStep(id=STEP_ID, tool=TOOL, tool_version=VERSION, args=plan_args(change)),)
        )

    def propose(
        self, who: Identity, request: ChangeRequest, start_run: Callable[..., RunRecord]
    ) -> tuple[PeopleChange, RunRecord | None]:
        """Records a change and either applies it at once (removals and disables) or starts the
        run that applies it once a security approver agrees. Raises `PeopleChangeRefused`."""
        if PROPOSER_ROLE not in who.roles:
            raise ForbiddenError("only an admin can propose a change to people")
        change, proposal = self.store.propose(who.tenant_id, who.user_id, request)
        if not proposal.needs_approval:
            return self.apply_now(change), None
        assert change.run_id is not None
        run = start_run(
            tenant_id=who.tenant_id,
            acting_user_id=who.user_id,
            roles=tuple(sorted(who.roles)),
            objective=f"Apply people change {change.id}",
            profile=PROFILE,
            run_id=change.run_id,
        )
        self.audit.record(run.run_id, "people.proposed", who.user_id, _audit_payload(change))
        return change, run

    def apply_now(self, change: PeopleChange) -> PeopleChange:
        """A change that only takes away, applied in the request through the same function and
        recorded `applied`, or settled `superseded`/`refused` with the function's code."""
        try:
            self.store.apply_immediate(change.id)
        except PeopleChangeRefused as exc:
            state = "superseded" if exc.code in SUPERSEDED else "refused"
            self.store.settle(change.id, state, exc.code)
            raise
        done = self.store.get(change.tenant_id, change.id)
        assert done is not None
        return done

    def finished(self, run: RunRecord) -> bool:
        """Settle the run's change from how the run ended (D7). An applied change was marked by
        the function; anything else that is still proposed is settled here. False while the
        apply is still being read back (M39 D7): its read-back decides, and finishes the run."""
        if run.profile != PROFILE or run.status not in RUN_TERMINAL:
            return True
        change = self.store.by_run(run.tenant_id, run.run_id)
        if change is None or change.state != "proposed":
            return True
        try:
            if self.steps.get(run.run_id, STEP_ID).status is StepStatus.AWAITING_READBACK:
                return False
        except StepNotFoundError:
            pass
        state, code = self._outcome(run)
        if self.store.settle(change.id, state, code):
            self.audit.record(
                run.run_id,
                "people.settled",
                ACTOR,
                {"change_id": change.id, "state": state, "code": code},
            )
        return True

    def _outcome(self, run: RunRecord) -> tuple[str, str | None]:
        try:
            step = self.steps.get(run.run_id, STEP_ID)
        except StepNotFoundError:
            step = None
        if run.status is RunStatus.CANCELLED or step is None:
            return "cancelled", "run_cancelled" if step is not None else "no_step"
        if step.status is StepStatus.REJECTED:
            return "rejected", None
        if step.status is StepStatus.DENIED:
            return "refused", "policy_denied"
        error = step.error or run.error or "run_ended"
        if error == "approval_expired":
            return "expired", error
        if error in SUPERSEDED:
            return "superseded", error
        if step.status is StepStatus.SUCCEEDED:
            # Succeeded but the change isn't applied: the read-back would have disagreed.
            return "refused", "not_applied"
        return "refused", error

    def settle_orphan(self, change: PeopleChange) -> bool:
        """A change with no run after ORPHAN_AGE (a crash between writing it and starting the
        run), or an immediate one never applied: cancelled; the admin proposes again."""
        code = "orphan_no_run" if change.run_id is not None else "orphan_not_applied"
        return self.store.settle(change.id, "cancelled", code)


__all__ = ["APPROVER_ROLE", "MANIFEST", "PeopleRuns", "plan_args"]
