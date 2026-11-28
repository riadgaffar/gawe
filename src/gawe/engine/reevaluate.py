"""Policy's decision on a step already decided, under given inputs (the next-day review, M16b;
the settings dry run, M30). Nothing is stored or signed into the run: the result is only read."""

import contextlib
from collections.abc import Mapping
from typing import Any

from gawe.core.history import HISTORY_VARIABLE, History
from gawe.core.models import PolicyDecision
from gawe.core.policy.engine import RuleEngine
from gawe.core.policy.rules import EvaluationContext
from gawe.core.records import StepRecord
from gawe.core.registry import ToolNotFoundError, ToolRegistry
from gawe.core.runs import RunRecord


def reevaluate(
    *,
    engine: RuleEngine,
    registry: ToolRegistry,
    history: History | None,
    variables: Mapping[str, Any],
    run: RunRecord,
    step: StepRecord,
) -> PolicyDecision | None:
    """The decision current rules make on `step`'s stored arguments with `variables`, and the
    app's history as it stood when the run started (M24), so later actions don't count. None for
    a tool version no longer registered or retired: current rules aren't written for it."""
    try:
        manifest = registry.get(step.tool, step.tool_version)
    except ToolNotFoundError:
        return None
    if manifest.retired:
        return None
    found = dict(variables)
    if history is not None and history.declared(step.tool):
        # Unreadable history leaves the variables out, and the step reads as changed.
        with contextlib.suppress(Exception):
            found[HISTORY_VARIABLE] = history.read(
                run, step.step_id, step.tool, step.resolved_args, as_of=run.created_at
            ).variables
    return engine.evaluate(
        EvaluationContext(
            run_id=run.run_id,
            step_id=step.step_id,
            manifest=manifest,
            resolved_args=step.resolved_args,
            acting_user_id=run.acting_user_id,
            user_roles=frozenset(run.roles),
            variables=found,
        )
    )
