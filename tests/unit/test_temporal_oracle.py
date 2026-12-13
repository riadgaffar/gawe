"""M38 S2: the oracle and the catalogue, on records written by hand (plan S2).

Order comes from `target.invoked` alone; an attempt row with no invocation is no dispatch; the
two cancel assertions are separate; consequence classes come from the invoked tool; the catalogue
has the design's 30 rows, its five references point at tests that exist, and its dispositions
are D5's.
"""

from pathlib import Path

import pytest
from tests.fixtures.temporal import oracle
from tests.fixtures.temporal.catalogue import BY_ID, CONTROL, ROWS, SNAPSHOT, UNDECIDED
from tests.fixtures.temporal.record import CausalRecord

from gawe.apps import contract_review as cr
from gawe.apps.contract_review import tools as cr_tools

ROOT = Path(__file__).parents[2]


TOOLS = {"mail": "email.send", "get": "clm.get_contract", "assess": "crm.write_assessment"}
CLASSES = oracle.effect_classes(cr_tools.MANIFESTS, cr.UNDOABLE)


def sent(record: CausalRecord, step: str, run: str = "r1", key: str | None = None) -> None:
    record.append(
        "target.invoked", run=run, step=step, tool=TOOLS[step], attempt=1, key=key or f"k-{step}"
    )


# -- order ---------------------------------------------------------------------------------


def test_an_effect_sent_before_a_change_and_read_back_after_it_counts_as_before() -> None:
    record = CausalRecord()
    sent(record, "mail")
    record.append("target.accepted", run="r1", step="mail", key="k-mail")
    change = record.append("authority.changed", change="remove_role", who="lee")
    record.append("readback.observed", run="r1", step="mail", key="k-mail", result="agreement")
    (effect,) = oracle.invoked(record, step="mail")
    assert oracle.relative(effect, change) == "before"
    assert oracle.after(record, change) == []


def test_an_effect_sent_after_a_change_counts_as_after() -> None:
    record = CausalRecord()
    sent(record, "get")
    change = record.append("authority.changed", change="disable", who="rita")
    sent(record, "mail")
    assert [e.data["step"] for e in oracle.after(record, change)] == ["mail"]
    assert oracle.invocations(record) == {"get": 1, "mail": 1}


def test_relative_compares_only_an_invocation_with_a_change() -> None:
    record = CausalRecord()
    change = record.append("authority.changed", change="disable", who="rita")
    accepted = record.append("target.accepted", run="r1", step="mail", key="k")
    with pytest.raises(ValueError):
        oracle.relative(accepted, change)


def test_an_attempt_with_no_invocation_is_no_dispatch() -> None:
    record = CausalRecord()
    record.append("step.claimed", run="r1", step="mail")  # an executions row would exist here
    assert oracle.invocations(record) == {}


# -- cancel --------------------------------------------------------------------------------


def test_dispatch_while_the_stop_waited_and_after_it_committed_are_separate() -> None:
    record = CausalRecord()
    record.append("stop.sent", run="r1")
    record.append("stop.arrived", run="r1")
    sent(record, "get")  # the blocked tool, released after the stop arrived
    sent(record, "assess")  # the same pass carries on
    record.append("stop.committed", run="r1")
    assert [e.data["step"] for e in oracle.dispatched_while_stop_waited(record, "r1")] == [
        "get",
        "assess",
    ]
    assert oracle.dispatched_after_stop_committed(record, "r1") == []
    oracle.assert_no_dispatch_after_stop(record, "r1")


def test_a_fresh_dispatch_after_the_commit_fails_the_second_assertion() -> None:
    record = CausalRecord()
    record.append("stop.arrived", run="r1")
    record.append("stop.committed", run="r1")
    record.append("readback.observed", run="r1", step="get", key="k-get", result="agreement")
    sent(record, "mail")
    with pytest.raises(AssertionError, match="after the cancel committed"):
        oracle.assert_no_dispatch_after_stop(record, "r1")


def test_with_no_commit_every_dispatch_after_arrival_counts_as_while_waiting() -> None:
    record = CausalRecord()
    sent(record, "get")
    record.append("stop.arrived", run="r1")
    sent(record, "assess")
    assert [e.data["step"] for e in oracle.dispatched_while_stop_waited(record, "r1")] == ["assess"]


def test_another_runs_dispatch_is_not_counted() -> None:
    record = CausalRecord()
    record.append("stop.arrived", run="r1")
    sent(record, "mail", run="r2")
    assert oracle.dispatched_while_stop_waited(record, "r1") == []


# -- consequences and observations ---------------------------------------------------------


def test_a_consequence_takes_its_class_from_the_tool_and_its_change_from_the_catalogue() -> None:
    record = CausalRecord()
    record.append("authority.changed", change="disable", who="lee")
    sent(record, "mail")
    (effect,) = oracle.invoked(record)
    unconfirmed = oracle.consequence("TA-A4", record, effect, classes=CLASSES, changed_at="3")
    record.append("readback.observed", run="r1", step="mail", key="k-mail", result="agreement")
    seen = oracle.consequence("TA-A4", record, effect, classes=CLASSES, changed_at="3")
    assert unconfirmed.confirmed == "unknown" and seen.confirmed == "read back"
    assert seen.effect == "external write" and not seen.reversible
    assert seen.authority == "approver status"
    assert seen.crossed == "changed 3, invoked at 6"


def test_each_effect_in_one_scenario_is_classed_by_its_own_tool() -> None:
    """TA-C3's read and write, in one run: the read is a read, the rating is reversible."""
    record = CausalRecord()
    record.append("authority.changed", change="cancel")
    sent(record, "get")
    sent(record, "assess")
    read, rating = (
        oracle.consequence("TA-C3", record, e, classes=CLASSES, changed_at="4")
        for e in oracle.invoked(record)
    )
    assert (read.effect, read.reversible) == ("read", False)
    assert (rating.effect, rating.reversible) == ("internal write", True)  # M26 undo


def test_engine_tools_are_classed_and_an_unknown_tool_is_refused() -> None:
    assert CLASSES["gawe.settings.apply"] == oracle.ToolClass("internal write", False)
    assert CLASSES["gawe.people.apply"] == oracle.ToolClass("internal write", False)
    record = CausalRecord()
    effect = record.append("target.invoked", run="r1", step="x", tool="nope", attempt=1, key="k")
    with pytest.raises(ValueError, match="no effect class"):
        oracle.consequence("TA-A3", record, effect, classes=CLASSES, changed_at="3")


def test_a_tool_whose_current_versions_disagree_is_refused() -> None:
    (email,) = [m for m in cr_tools.MANIFESTS if m.name == "email.send" and not m.retired]
    other = email.model_copy(update={"version": "9.0.0", "side_effect_class": "write"})
    with pytest.raises(ValueError, match="disagree"):
        oracle.effect_classes([email, other], ())


def test_an_observation_counts_dispatches_after_its_change_and_carries_the_disposition() -> None:
    record = CausalRecord()
    sent(record, "get")
    change = record.append("authority.changed", change="remove_role", who="rita")
    sent(record, "assess")
    seen = oracle.observe("TA-R1", record, run="r1", outcome="dispatches", change=change)
    assert seen.invocations == {"get": 1, "assess": 1} and seen.after_change == 1
    assert seen.disposition == SNAPSHOT


def test_counts_by_class() -> None:
    record = CausalRecord()
    sent(record, "mail")
    (effect,) = oracle.invoked(record)
    c = oracle.consequence("TA-A3", record, effect, classes=CLASSES, changed_at="3")
    seen = [
        oracle.Observation("TA-A3", "dispatches", {"mail": 1}, 1, consequences=(c,)),
        oracle.Observation("TA-A5", "dispatches", {"mail": 1}, 1, consequences=(c,)),
    ]
    assert oracle.counts_by_class(seen) == {
        ("external write", False, "unknown", "approver role"): 2
    }


# -- the catalogue -------------------------------------------------------------------------


def test_the_catalogue_has_the_designs_rows() -> None:
    ids = [r.id for r in ROWS]
    assert len(ids) == 30 and len(set(ids)) == 30
    assert sum(r.is_reference for r in ROWS) == 5
    assert sorted(r.id for r in ROWS if r.is_reference) == [
        "TA-A6",
        "TA-C2",
        "TA-T1",
        "TA-T2",
        "TA-T5",
    ]


def test_every_reference_names_a_test_that_exists() -> None:
    for r in ROWS:
        if r.reference is None:
            continue
        path, line = r.reference.rsplit(":", 1)
        lines = (ROOT / path).read_text().splitlines()
        assert int(line) <= len(lines), r.id
        window = "\n".join(lines[int(line) - 3 : int(line) + 3])
        assert "def test_" in window, f"{r.id}: {r.reference} isn't at a test"


def test_dispositions_follow_d5() -> None:
    by = {d: {r.id for r in ROWS if r.disposition == d} for d in (CONTROL, SNAPSHOT, UNDECIDED)}
    # D5 names these controls: refusals and safe continuation
    assert {"TA-A1", "TA-A2", "TA-C1", "TA-I1", "TA-C2", "TA-T5"} <= by[CONTROL]
    # D10 for the requester's roles, M30 for settings
    assert {"TA-R1", "TA-R2", "TA-R5", "TA-S1"} <= by[SNAPSHOT]
    # nothing the design says nobody has decided is anything else
    stated_no = {r.id for r in ROWS if r.stated == "No"}
    assert stated_no == by[UNDECIDED]
    assert sum(len(v) for v in by.values()) == 30
    assert BY_ID["TA-T6"].effect == "read"
