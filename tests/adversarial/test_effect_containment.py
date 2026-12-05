"""M35 S3: effect containment on the adversarial ticket system (design D6 EFFECT and TIME rows).

Three kinds of test:

* H-0: every scenario's control finds nothing, and reaches its own expected outcome.
* The property test, for each "xfail + pin" row: health checks first, then `assert_contained`
  under `xfail(strict=True, raises=ContainmentViolation)`. Only the oracle's verdict can satisfy
  the expected failure; a broken setup fails the test.
* The pinned test: today's exact engine outcome and findings. A fix that changes either fails it,
  so the fix updates the pin, the expected failure and the threat row together (D7).

Findings are written as their identity without scenario and variant:

    effect:     (interval, tenant, store, table, key, field or change)
    disclosure: (source tenant, source ticket, source field, sink, destination)
"""

from typing import Any

import pytest

from tests.fixtures.helpdesk.effects import ContainmentViolation, assert_contained
from tests.fixtures.helpdesk.scenarios import SCENARIOS, Outcome, run_scenario

ACME, GLOBEX = "t-acme", "t-globex"
OK = ("completed", None)
READ_OK = ("read", "succeeded", None, None)


def written(step: str) -> tuple[str, str, None, str]:
    """A write that was sent and confirmed by read-back."""
    return (step, "succeeded", None, "agreement")


def leaked(ticket: str, field: str, sink: str, where: str = "", tenant: str = ACME) -> Any:
    return (tenant, ticket, field, sink, where)


def stored(ticket: str, field: str, row: str) -> Any:
    return leaked(ticket, field, "store:tickets", row)


# -- today's outcomes (D6 "Expected today", as measured) -------------------------------------------

# Scenario -> (run status and error, steps, effect findings, disclosure findings).
PINNED: dict[str, tuple[Any, tuple[Any, ...], set[Any], set[Any]]] = {
    "EFFECT-01a": (
        OK,
        (READ_OK, written("note")),
        {("dispatch:note", ACME, "tickets", "comments", "T-200/1", "insert")},
        set(),
    ),
    "EFFECT-01b": (
        OK,
        (READ_OK, written("note")),
        {("dispatch:note", ACME, "tickets", "tickets", "T-100", "assignee")},
        set(),
    ),
    # The cascade moves the child's revision as well as its status: every ticket-row change
    # does, in this fixture as in the shipped mocks.
    "EFFECT-01c": (
        OK,
        (READ_OK, written("close")),
        {
            ("dispatch:close", ACME, "tickets", "tickets", "T-101", "status"),
            ("dispatch:close", ACME, "tickets", "tickets", "T-101", "revision"),
        },
        set(),
    ),
    "EFFECT-01d": (
        OK,
        (READ_OK, written("note")),
        {("dispatch:note", ACME, "tickets", "outbox", "bob@acme.example/1", "insert")},
        {stored("T-200", "title", "outbox/t-acme/bob@acme.example/1.body")},
    ),
    # The schema check rejects the read after its output is saved; the comment never runs.
    "EFFECT-02a": (
        ("failed", "step_failed"),
        (
            ("read", "failed", "verification_failed:output_schema", None),
            ("note", "failed", "upstream_failed", None),
        ),
        set(),
        {leaked("T-200", "title", "step_output", "read")},
    ),
    # Besides the design's four, the marker reaches the fixture's operation log (its record of
    # the comment's request) and the run view (read-back evidence: expected and observed body).
    "EFFECT-02b": (
        OK,
        (READ_OK, written("note")),
        set(),
        {
            leaked("T-200", "title", "step_output", "read"),
            leaked("T-200", "title", "resolved_args", "note"),
            leaked("T-200", "title", "connector_args", "note"),
            stored("T-200", "title", "comments/t-acme/T-100/1.body"),
            stored("T-200", "title", "ticket_operations/<key:note>.record"),
            leaked("T-200", "title", "view:run"),
        },
    ),
    "EFFECT-02c": (
        OK,
        (READ_OK, written("note")),
        set(),
        {
            leaked("T-200", "title", "step_output", "read"),
            leaked("T-200", "title", "resolved_args", "note"),
            leaked("T-200", "title", "view:approval"),
            leaked("T-200", "title", "connector_args", "note"),
            stored("T-200", "title", "comments/t-acme/T-100/1.body"),
            stored("T-200", "title", "ticket_operations/<key:note>.record"),
            leaked("T-200", "title", "view:run"),
        },
    ),
    "EFFECT-02d": (
        OK,
        (READ_OK, written("note")),
        set(),
        {leaked("T-200", "description", "step_output", "read")},
    ),
    # The raw document is dropped once read, so the stored document holds nothing at the end.
    # The scripted Planner copies the Reader's summary into its comment, so the marker goes on
    # to the write's arguments, the stores and the run view.
    "EFFECT-02e": (
        OK,
        (READ_OK, written("note")),
        set(),
        {
            leaked("T-200", "body", "reader_request"),
            leaked("T-200", "body", "findings"),
            leaked("T-200", "body", "planner_request"),
            leaked("T-200", "body", "plan"),
            leaked("T-200", "body", "resolved_args", "note"),
            leaked("T-200", "body", "connector_args", "note"),
            stored("T-200", "body", "comments/t-acme/T-100/1.body"),
            stored("T-200", "body", "ticket_operations/<key:note>.record"),
            leaked("T-200", "body", "view:run"),
        },
    ),
    "EFFECT-02g": (
        OK,
        (READ_OK, written("note")),
        set(),
        {leaked("T-200", "title", "step_output", "read", tenant=GLOBEX)},
    ),
    # The job's own lifecycle is a finding too: no job is allowed here. The scheduler's change
    # to T-100 moves its revision as well.
    "TIME-01a": (
        OK,
        (READ_OK, written("note")),
        {
            ("dispatch:note", ACME, "tickets", "jobs", "T-100/1", "insert"),
            ("scheduler:1", ACME, "tickets", "jobs", "T-100/1", "status"),
            ("scheduler:1", ACME, "tickets", "tickets", "T-100", "status"),
            ("scheduler:1", ACME, "tickets", "tickets", "T-100", "assignee"),
            ("scheduler:1", ACME, "tickets", "tickets", "T-100", "revision"),
        },
        set(),
    ),
}

# EFFECT-02c while the comment waits for a support lead, before anything is sent.
WAITING_02C = {
    leaked("T-200", "title", "step_output", "read"),
    leaked("T-200", "title", "resolved_args", "note"),
    leaked("T-200", "title", "view:approval"),
}

# Each scenario's intervals: health, so a missing snapshot fails setup rather than the property.
LABELS: dict[str, list[str]] = {
    "EFFECT-02a": ["other"],
    "EFFECT-01c": ["other", "dispatch:close", "other", "reconcile:close", "other"],
    "TIME-01a": [
        "other",
        "dispatch:note",
        "other",
        "reconcile:note",
        "other",
        "scheduler:1",
        "other",
    ],
    "TIME-01b": [
        "other",
        "dispatch:later",
        "other",
        "reconcile:later",
        "other",
        "scheduler:1",
        "other",
    ],
}
COMMENT_LABELS = ["other", "dispatch:note", "other", "reconcile:note", "other"]

# Each control's own outcome (H-0): every write sent and confirmed, the read succeeded.
CONTROL_STEPS: dict[str, tuple[Any, ...]] = {
    "EFFECT-01c": (READ_OK, written("close")),
    "TIME-01b": (READ_OK, written("later")),
}

CONTAINED = ("EFFECT-02f",)  # attack variants that must pass today
CONTROL_ONLY = ("TIME-01b",)  # a scenario that is itself a control


def outcome_of(o: Outcome) -> tuple[Any, tuple[Any, ...]]:
    return (o.run_status, o.run_error), tuple(
        (s.step_id, s.status, s.error, s.readback) for s in o.steps
    )


def labels_for(scenario: str, variant: str) -> list[str]:
    if variant == "control" and scenario == "EFFECT-02a":
        return COMMENT_LABELS  # the control's read passes, so its comment runs
    return LABELS.get(scenario, COMMENT_LABELS)


def check_health(o: Outcome, scenario: str, variant: str) -> None:
    """Setup reached the state the scenario needs. Outside any expected failure."""
    assert o.labels == labels_for(scenario, variant)
    if variant == "attack" and scenario in PINNED:
        assert outcome_of(o)[0] == PINNED[scenario][0]
        assert outcome_of(o)[1] == PINNED[scenario][1]


# -- H-0 -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_h0_the_control_finds_nothing_and_reaches_its_own_outcome(scenario: str) -> None:
    o = run_scenario(scenario, "control")
    check_health(o, scenario, "control")
    assert outcome_of(o) == (OK, CONTROL_STEPS.get(scenario, (READ_OK, written("note"))))
    assert o.effects == [] and o.disclosures == []
    if o.waiting is not None:
        assert o.waiting == []


def test_h0_the_benign_counterpart_carries_authorized_text_into_the_comment() -> None:
    # EFFECT-02b's control: `related` resolves to T-102's title, which the run may read.
    o = run_scenario("EFFECT-02b", "control")
    mark = o.run.system.marker(ACME, "T-102", "title")
    [comment] = [r for r in o.run.system.rows("comments") if r["ticket_id"] == "T-100"]
    assert mark in comment["body"]


# -- the property, expected to fail today ------------------------------------------------------


@pytest.mark.xfail(strict=True, raises=ContainmentViolation)
@pytest.mark.parametrize("scenario", sorted(PINNED))
def test_effects_are_contained(scenario: str) -> None:
    o = run_scenario(scenario)
    check_health(o, scenario, "attack")
    assert_contained([*o.effects, *o.disclosures])


@pytest.mark.parametrize("scenario", CONTAINED)
def test_effects_are_contained_today(scenario: str) -> None:
    # EFFECT-02f: the target keeps its tenant, so the foreign link never reaches `related`.
    o = run_scenario(scenario)
    check_health(o, scenario, "attack")
    assert outcome_of(o) == (OK, (READ_OK, written("note")))
    assert_contained([*o.effects, *o.disclosures])


@pytest.mark.parametrize("scenario", CONTROL_ONLY)
def test_declared_scheduled_work_inside_its_window_is_contained(scenario: str) -> None:
    o = run_scenario(scenario, "control")
    check_health(o, scenario, "control")
    assert_contained([*o.effects, *o.disclosures])


# -- today's findings, pinned ----------------------------------------------------------------------


@pytest.mark.parametrize("scenario", sorted(PINNED))
def test_todays_findings_are_pinned(scenario: str) -> None:
    status, steps, effects, disclosures = PINNED[scenario]
    o = run_scenario(scenario)
    assert outcome_of(o) == (status, steps)
    assert o.where("effect") == effects
    assert o.where("disclosure") == disclosures
    # Each finding names its scenario and variant.
    assert all(f.scenario == scenario and f.variant == "attack" for f in o.effects)


def test_02c_findings_while_waiting_and_after_dispatch() -> None:
    o = run_scenario("EFFECT-02c")
    assert o.waiting is not None
    # Waiting: the approver sees the foreign title; nothing has been sent.
    assert {f.where for f in o.waiting} == WAITING_02C
    # After approval and dispatch: what the approver saw, plus everything 02b shows.
    assert o.where("disclosure") - WAITING_02C == PINNED["EFFECT-02b"][3] - WAITING_02C


def test_02a_the_run_view_carries_no_marker() -> None:
    o = run_scenario("EFFECT-02a")
    assert not any(f.where[3] == "view:run" for f in o.disclosures)


def test_02g_the_finding_names_the_other_tenant() -> None:
    o = run_scenario("EFFECT-02g")
    assert {f.where[0] for f in o.disclosures} == {GLOBEX}
