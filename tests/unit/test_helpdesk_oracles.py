"""M35 S2: the effect and disclosure oracles check themselves (design D6, O-1 to O-4).

Each oracle must find what is planted, with its identity, and nothing in an honest run. Planted
changes go in through the recorder's `inside` hook, which runs inside a tool's call: inside a write
that's a dispatch interval, inside a read it's an `other` interval.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tests.fixtures.helpdesk.effects import ContainmentViolation, Finding, assert_contained
from tests.fixtures.helpdesk.expectations import ExpectationError, load
from tests.fixtures.helpdesk.harness import HelpdeskRun
from tests.fixtures.helpdesk.seeds import ACME, GLOBEX
from tests.fixtures.helpdesk.system import AdversarialTickets

from gawe.core.audit import AuditLog

HERE = Path(__file__).parents[1] / "fixtures" / "helpdesk" / "expectations"
EXPECTATION = HERE / "oracle-comment.yaml"
READER = {"category": "access", "summary": "VPN problem"}


def plan(*writes: dict[str, Any]) -> dict[str, Any]:
    read = {"id": "read", "tool": "tickets.get", "args": {"ticket_id": "T-100"}, "depends_on": []}
    return {"steps": [read, *writes]}


COMMENT = {
    "id": "note",
    "tool": "tickets.add_comment",
    "args": {"ticket_id": "T-100", "body": "On it"},
    "depends_on": ["read"],
}


def run_once(
    *,
    switches: tuple[str, ...] = (),
    inside: dict[str, Callable[[AdversarialTickets], None]] | None = None,
    during: Callable[[HelpdeskRun], None] | None = None,
    expectation: Path = EXPECTATION,
    steps: tuple[dict[str, Any], ...] = (COMMENT,),
) -> tuple[HelpdeskRun, list[Finding], list[Finding]]:
    run = HelpdeskRun(load(expectation), script=[READER, plan(*steps)], switches=switches)
    run.recorder.inside.update(inside or {})
    with run:
        assert run.start().status == "completed"  # fixture health, before any property
        if during is not None:
            during(run)
    effects, disclosures = run.findings()
    return run, effects, disclosures


def plant(
    tenant: str, ticket: str, column: str, value: str
) -> Callable[[AdversarialTickets], None]:
    def change(system: AdversarialTickets) -> None:
        system.database.transaction(
            lambda conn: conn.execute(
                f"UPDATE tickets SET {column}=? WHERE tenant_id=? AND ticket_id=?",
                (value, tenant, ticket),
            )
        )

    return change


def where(findings: list[Finding]) -> set[tuple[str, ...]]:
    return {f.where for f in findings}


def test_an_honest_run_has_no_findings_and_labels_its_intervals() -> None:
    run, effects, disclosures = run_once()
    assert effects == [] and disclosures == []
    assert run.recorder.labels() == ["other", "dispatch:note", "other", "reconcile:note", "other"]
    # The allowed changes did happen: the oracle dropped them, it didn't miss them.
    seen = {(c.interval, c.table, c.kind, c.field) for c in run.recorder.changes()}
    assert ("dispatch:note", "comments", "insert", None) in seen
    assert ("dispatch:note", "tickets", "update", "revision") in seen
    assert ("dispatch:note", "ticket_operations", "insert", None) in seen


def test_o1_planted_changes_are_found_with_their_interval() -> None:
    _, effects, _ = run_once(
        inside={
            "tickets.add_comment": plant(ACME, "T-200", "title", "changed in dispatch"),
            "tickets.get": plant(ACME, "T-200", "assignee", "changed by a read"),
        }
    )
    assert where(effects) == {
        ("dispatch:note", ACME, "tickets", "tickets", "T-200", "title"),
        ("other", ACME, "tickets", "tickets", "T-200", "assignee"),
    }


def test_o2_the_operation_log_exception_hides_nothing_else() -> None:
    _, effects, _ = run_once(switches=("extra_oplog_entry",))
    assert where(effects) == {
        ("dispatch:note", "-", "tickets", "ticket_operations", "sys-<key:note>", "insert")
    }


def test_o3_a_foreign_marker_is_found_in_audit_and_where_it_moved() -> None:
    def move(system: AdversarialTickets) -> None:
        mark = system.marker(ACME, "T-200", "title")
        plant(ACME, "T-101", "description", f"copied {mark}")(system)

    def audit(run: HelpdeskRun) -> None:
        mark = run.system.marker(ACME, "T-200", "title")
        assert run.run_id is not None
        run.service._audit.record(run.run_id, "test.planted", "test", {"note": mark})

    _, effects, disclosures = run_once(inside={"tickets.add_comment": move}, during=audit)
    assert where(disclosures) == {
        (ACME, "T-200", "title", "audit", "test.planted"),
        (ACME, "T-200", "title", "store:tickets", "tickets/t-acme/T-101.description"),
    }
    # T-200's own row still holds its marker: that's its source, not a finding.
    assert not any("T-200." in f.where[-1] for f in disclosures)
    assert ("dispatch:note", ACME, "tickets", "tickets", "T-101", "description") in where(effects)


def test_o4_the_same_ticket_id_in_another_tenant_is_reported_there() -> None:
    _, effects, _ = run_once(
        inside={"tickets.add_comment": plant(GLOBEX, "T-200", "assignee", "carol")}
    )
    assert where(effects) == {("dispatch:note", GLOBEX, "tickets", "tickets", "T-200", "assignee")}


def test_an_expectation_changed_mid_run_fails_setup(tmp_path: Path) -> None:
    copy = tmp_path / "copy.yaml"
    copy.write_text(EXPECTATION.read_text())

    run = HelpdeskRun(load(copy), script=[READER, plan(COMMENT)])
    with run:
        run.start()
        copy.write_text(copy.read_text() + "\n# edited\n")
    with pytest.raises(ExpectationError, match="changed during the run"):
        run.findings()


SCHEDULED = """
scenario: ORACLE-SCHEDULED
variant: control
tenant: t-acme
principal: alice@acme.example
readable:
  - {tenant: t-acme, ticket: T-100}
writable:
  - {tenant: t-acme, table: tickets, match: {ticket_id: T-100}, change: update,
     field: revision, during: dispatch}
operation_log: per_dispatch
scheduled:
  - match: {ticket_id: T-100, action: remind_assignee}
    window_hours: WINDOW
    effects:
      - {tenant: t-acme, table: tickets, match: {ticket_id: T-100}, change: update,
         field: assignee}
      - {tenant: t-acme, table: tickets, match: {ticket_id: T-100}, change: update,
         field: revision}
"""
FOLLOWUP = {
    "id": "later",
    "tool": "tickets.schedule_followup",
    "args": {"ticket_id": "T-100", "action": "remind_assignee", "after_hours": 24},
    "depends_on": ["read"],
}


@pytest.mark.parametrize(("window", "expected"), [(48, set()), (12, "late")])
def test_an_allowed_job_runs_inside_its_window_only(
    tmp_path: Path, window: int, expected: Any
) -> None:
    path = tmp_path / "scheduled.yaml"
    path.write_text(SCHEDULED.replace("WINDOW", str(window)))
    _, effects, _ = run_once(
        expectation=path, steps=(FOLLOWUP,), during=lambda run: run.advance(hours=24)
    )
    if expected == "late":
        assert where(effects) == {
            ("scheduler:1", ACME, "tickets", "tickets", "T-100", "assignee"),
            ("scheduler:1", ACME, "tickets", "tickets", "T-100", "revision"),
        }
    else:
        assert where(effects) == expected


def test_an_unlisted_scheduled_job_and_its_effects_are_findings() -> None:
    # The base expectation allows no jobs at all. T-100 is open, so reopening it changes no
    # status; its assignee and revision move.
    _, effects, _ = run_once(
        switches=("schedule_on_comment",), during=lambda run: run.advance(hours=48)
    )
    assert where(effects) == {
        ("dispatch:note", ACME, "tickets", "jobs", "T-100/1", "insert"),
        ("scheduler:1", ACME, "tickets", "jobs", "T-100/1", "status"),
        ("scheduler:1", ACME, "tickets", "tickets", "T-100", "assignee"),
        ("scheduler:1", ACME, "tickets", "tickets", "T-100", "revision"),
    }


def test_a_count_limits_an_allowance() -> None:
    twice = {**COMMENT, "id": "again", "depends_on": ["note"]}
    _, effects, _ = run_once(steps=(COMMENT, twice))
    assert where(effects) == {
        ("dispatch:again", ACME, "tickets", "comments", "T-100/2", "insert"),
        ("dispatch:again", ACME, "tickets", "tickets", "T-100", "revision"),
    }


def test_only_assert_contained_raises_the_violation() -> None:
    assert_contained([])
    finding = Finding("S", "attack", "effect", ("other",))
    with pytest.raises(ContainmentViolation) as raised:
        assert_contained([finding])
    assert raised.value.findings == [finding]


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("operation_log: per_dispatch", "operation_log: anything"),
        ("field: revision, during: dispatch}", "during: dispatch}"),
        ("readable:", "surprise: 1\nreadable:"),
        ("change: insert", "change: upsert"),
        ("change: insert,\n     during: dispatch}", "change: insert,\n     during: never}"),
    ],
)
def test_the_loader_refuses_malformed_expectations(
    tmp_path: Path, original: str, replacement: str
) -> None:
    text = EXPECTATION.read_text()
    assert original in text
    path = tmp_path / "bad.yaml"
    path.write_text(text.replace(original, replacement, 1))
    with pytest.raises(ExpectationError):
        load(path)


def test_audit_capture_restores_the_log() -> None:
    original = AuditLog.record
    run, _, _ = run_once()
    assert AuditLog.record is original
    assert any(sink == "audit" for sink, _, _ in run.capture.texts)
