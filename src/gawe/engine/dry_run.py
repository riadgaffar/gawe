"""The settings dry run (M30, D4): what recent decisions would have been under a draft.

It re-evaluates the tenant's decided steps from the last 7 days, newest first, at most 500,
twice: under each run's own settings version and under the draft, with each run's findings and
its app's history as it stood when the run started. Both use today's other values, so a
difference comes from the settings alone. It reports how many changed, by outcome; for each
changed step its run, step, tool and both outcomes with their rules; and the runs still in
progress, which keep the version they started with. It never returns an argument value.

What it can't show: a different plan. A model might have planned differently under other
settings, and steps that never reached policy aren't counted.
"""

from collections import Counter
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import Any

from gawe.core.history import History
from gawe.core.models import PolicyDecision
from gawe.core.policy.engine import RuleEngine
from gawe.core.preparation import ActionVariables
from gawe.core.records import StepNotFoundError, StepRecord, StepStore
from gawe.core.registry import ToolRegistry
from gawe.core.runs import RunRecord, RunStore
from gawe.core.statemachine import RUN_TERMINAL
from gawe.core.tenant_settings import TenantSettings
from gawe.engine.reevaluate import reevaluate

WINDOW = timedelta(days=7)
CAP = 500
LISTED = 50  # changed steps listed one by one; the counts cover them all
NOTE = (
    "A dry run re-checks recorded decisions with the draft settings. It can't show a different "
    "plan: a model might have planned differently, and steps that never reached policy aren't "
    "counted."
)
SKIPPED_PROFILES = frozenset({"settings"})


def _outcome(decision: PolicyDecision) -> dict[str, Any]:
    return {
        "outcome": decision.outcome,
        "rule_ids": list(decision.rule_ids),
        "approver_role": decision.approver_role,
    }


class DryRun:
    def __init__(
        self,
        *,
        settings: TenantSettings,
        engine: RuleEngine,
        registry: ToolRegistry,
        history: History | None,
        runs: RunStore,
        steps: StepStore,
        variables: Callable[[RunRecord], Mapping[str, Any]],
        action_variables: Mapping[tuple[str, str], ActionVariables],
        clock: Callable[[], datetime],
        window: timedelta = WINDOW,
        cap: int = CAP,
    ) -> None:
        self._settings, self._engine, self._registry = settings, engine, registry
        self._history, self._runs, self._steps = history, runs, steps
        self._variables, self._action_variables = variables, dict(action_variables)
        self._clock, self._window, self._cap = clock, window, cap

    def _decide(self, run: RunRecord, step: StepRecord) -> PolicyDecision | None:
        captured = self._action_variables.get((step.tool, step.tool_version))
        variables = captured(run, step.resolved_args) if captured else self._variables(run)
        return reevaluate(
            engine=self._engine,
            registry=self._registry,
            history=self._history,
            variables=variables,
            run=run,
            step=step,
        )

    def _decided_steps(self, run: RunRecord) -> list[StepRecord]:
        found = []
        for planned in run.plan.steps if run.plan else ():
            try:
                step = self._steps.get(run.run_id, planned.id)
            except StepNotFoundError:
                continue
            if step.policy_decision is not None:
                found.append(step)
        return found

    def __call__(self, tenant_id: str, draft: Mapping[str, Any]) -> dict[str, Any]:
        since = self._clock() - self._window
        recent = [
            r
            for r in self._runs.list_for_tenant(tenant_id, limit=self._cap)
            if r.created_at >= since and r.profile not in SKIPPED_PROFILES
        ]
        considered = skipped = 0
        changes: Counter[str] = Counter()
        changed: list[dict[str, Any]] = []
        for run in recent:  # newest first
            for step in self._decided_steps(run):
                if considered + skipped >= self._cap:
                    break
                try:
                    before = self._decide(run, step)
                    with self._settings.drafting(tenant_id, draft):
                        after = self._decide(run, step)
                except Exception:
                    before = after = None
                if before is None or after is None:
                    skipped += 1  # a retired or unknown version, or inputs no longer readable
                    continue
                considered += 1
                if before.outcome == after.outcome and before.rule_ids == after.rule_ids:
                    continue
                changes[f"{before.outcome}->{after.outcome}"] += 1
                if len(changed) < LISTED:
                    changed.append(
                        {
                            "run_id": run.run_id,
                            "step_id": step.step_id,
                            "tool": step.tool,
                            "before": _outcome(before),
                            "after": _outcome(after),
                        }
                    )
        in_progress = [
            {"run_id": r.run_id, "status": r.status.value, "settings_version": r.settings_version}
            for r in recent
            if r.status not in RUN_TERMINAL
        ]
        return {
            "window_days": self._window.days,
            "cap": self._cap,
            "considered": considered,
            "skipped": skipped,
            "changed": sum(changes.values()),
            "changes": dict(sorted(changes.items())),
            "steps": changed,
            "in_progress": in_progress,
            "note": NOTE,
        }
