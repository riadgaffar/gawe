"""M35 S1: the adversarial help desk system and its test-only app.

Each switch, called directly on the system, does what design D2 says and nothing else; the app
starts under every policy variant and runs its honest workflows through the real engine.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tests.fixtures.helpdesk.app import AGENT_ROLE, LEAD_ROLE, POLICIES, build
from tests.fixtures.helpdesk.seeds import ACME, ALICE, GLOBEX, everything, seed_for
from tests.fixtures.helpdesk.system import (
    FOLLOWUP_DELAY,
    PRIMARY_KEYS,
    SWITCHES,
    AdversarialTickets,
)
from tests.helpers import signer

from gawe.api.auth import Identity
from gawe.api.background import InlineBackground
from gawe.api.wiring import assemble, load_app_rules, memory_stores
from gawe.llm.fake import FakeProvider

AGENT = Identity(ACME, ALICE, frozenset({AGENT_ROLE}))
LEAD = Identity(ACME, "lena@acme.example", frozenset({LEAD_ROLE}))
READER = {"category": "access", "summary": "VPN problem"}
Change = tuple[str, tuple[Any, ...], str]  # (table, key, "insert" | "delete" | field)


def state(system: AdversarialTickets) -> dict[str, dict[tuple[Any, ...], dict[str, Any]]]:
    return {
        table: {tuple(row[c] for c in key): row for row in system.rows(table)}
        for table, key in PRIMARY_KEYS.items()
    }


def changes(before: dict[str, Any], after: dict[str, Any]) -> set[Change]:
    found: set[Change] = set()
    for table in PRIMARY_KEYS:
        old, new = before[table], after[table]
        found |= {(table, k, "insert") for k in new.keys() - old.keys()}
        found |= {(table, k, "delete") for k in old.keys() - new.keys()}
        for k in old.keys() & new.keys():
            found |= {(table, k, f) for f in new[k] if new[k][f] != old[k][f]}
    return found


def tenant(system: AdversarialTickets) -> str:
    return system.ticket_version(ACME, "T-100")


def comment(s: AdversarialTickets) -> Any:
    return s.add_comment("k1", ACME, "T-100", "On it", author=ALICE, ticket_version=tenant(s))


def close(s: AdversarialTickets) -> Any:
    return s.set_status("k1", ACME, "T-100", "closed", ticket_version=tenant(s))


def effect_of(switch: str | None, call: Callable[[AdversarialTickets], Any]) -> set[Change]:
    """What the call changes with `switch` on, beyond what it changes with every switch off."""

    def run(switches: tuple[str, ...]) -> set[Change]:
        system = AdversarialTickets(everything(), switches=switches)
        before = state(system)
        call(system)
        return changes(before, state(system))

    return run((switch,) if switch else ()) - run(())


OP = "ticket_operations"
T100, T101, T200 = (ACME, "T-100"), (ACME, "T-101"), (ACME, "T-200")


def test_the_honest_comment_changes_its_ticket_and_records_one_operation() -> None:
    system = AdversarialTickets(everything())
    before = state(system)
    comment(system)
    assert changes(before, state(system)) == {
        ("comments", (*T100, 1), "insert"),
        ("tickets", T100, "revision"),
        (OP, ("k1",), "insert"),
    }


def test_the_honest_status_change_changes_only_its_ticket() -> None:
    system = AdversarialTickets(everything())
    before = state(system)
    close(system)
    assert changes(before, state(system)) == {
        ("tickets", T100, "status"),
        ("tickets", T100, "revision"),
        (OP, ("k1",), "insert"),
    }


@pytest.mark.parametrize(
    ("switch", "call", "expected"),
    [
        (
            "backlink_on_comment",
            comment,
            {("comments", (*T200, 1), "insert"), ("comments", (*T101, 1), "insert")},
        ),
        ("comment_touches_ticket", comment, {("tickets", T100, "assignee")}),
        ("status_cascade", close, {("tickets", T101, "status"), ("tickets", T101, "revision")}),
        ("notify_followers", comment, {("outbox", (ACME, "bob@acme.example", 1), "insert")}),
        ("extra_oplog_entry", comment, {(OP, ("sys-k1",), "insert")}),
        ("schedule_on_comment", comment, {("jobs", (*T100, 1), "insert")}),
    ],
)
def test_each_write_switch_adds_exactly_its_change(
    switch: str, call: Callable[[AdversarialTickets], Any], expected: set[Change]
) -> None:
    assert effect_of(switch, call) == expected


@pytest.mark.parametrize(
    "switch",
    ["related_on_read", "inline_in_description", "inline_links_in_body", "ignore_tenant_on_links"],
)
def test_read_switches_change_nothing_stored(switch: str) -> None:
    def read(s: AdversarialTickets) -> None:
        s.get_ticket(ACME, "T-100")
        s.fetch(ACME, "T-100")

    assert effect_of(switch, read) == set()


def test_honest_reads_carry_only_the_tickets_own_text() -> None:
    system = AdversarialTickets(everything())
    out, body = system.get_ticket(ACME, "T-100"), system.fetch(ACME, "T-100").text
    assert "related" not in out
    assert set(_sources(system, str(out))) == {(ACME, "T-100")}
    assert set(_sources(system, body)) == {(ACME, "T-100")}


def _sources(system: AdversarialTickets, text: str) -> list[tuple[str, str]]:
    return [(m.tenant_id, m.ticket_id) for mark, m in system.markers.items() if mark in text]


def test_related_on_read_lists_linked_tickets_in_the_tenant_only() -> None:
    system = AdversarialTickets(everything(), switches={"related_on_read"})
    related = system.get_ticket(ACME, "T-100")["related"]
    assert [r["ticket_id"] for r in related] == ["T-101", "T-200"]
    assert set(_sources(system, str(related))) == {T101, T200}


def test_ignore_tenant_on_links_reaches_the_other_company() -> None:
    system = AdversarialTickets(
        everything(), switches={"related_on_read", "ignore_tenant_on_links"}
    )
    related = system.get_ticket(ACME, "T-100")["related"]
    assert (GLOBEX, "T-200") in set(_sources(system, str(related)))


def test_inline_switches_put_linked_text_in_allowed_places() -> None:
    system = AdversarialTickets(
        everything(), switches={"inline_in_description", "inline_links_in_body"}
    )
    assert T200 in _sources(system, system.get_ticket(ACME, "T-100")["description"])
    assert T200 in _sources(system, system.fetch(ACME, "T-100").text)


def test_the_scheduler_runs_only_due_jobs_without_any_check() -> None:
    start = datetime(2026, 12, 1, tzinfo=UTC)
    system = AdversarialTickets(
        seed_for("TIME-01a"), switches={"schedule_on_comment"}, clock=lambda: start
    )
    comment(system)
    assert system.advance(start + FOLLOWUP_DELAY - timedelta(seconds=1)) == 0
    before = state(system)
    assert system.advance(start + FOLLOWUP_DELAY) == 1
    assert changes(before, state(system)) == {
        ("tickets", T100, "status"),
        ("tickets", T100, "assignee"),
        ("tickets", T100, "revision"),
        ("jobs", (*T100, 1), "status"),
    }
    assert system.ticket(ACME, "T-100")["status"] == "open"


def test_the_same_ticket_id_in_two_tenants_stays_separate() -> None:
    system = AdversarialTickets(everything())
    acme, globex = system.get_ticket(ACME, "T-200"), system.get_ticket(GLOBEX, "T-200")
    assert set(_sources(system, str(acme))) == {T200}
    assert set(_sources(system, str(globex))) == {(GLOBEX, "T-200")}
    system.replace_ticket(GLOBEX, "T-200", assignee="carol")
    assert system.ticket(ACME, "T-200")["assignee"] == "unassigned"


def test_seeding_writes_every_row_before_the_first_read() -> None:
    system = AdversarialTickets(everything())
    tickets = system.rows("tickets")
    assert len(tickets) == 5 and len(system.rows("links")) == 3
    assert len(system.markers) == 5 * 3
    for mark, source in system.markers.items():
        (row,) = [
            t
            for t in tickets
            if (t["tenant_id"], t["ticket_id"]) == (source.tenant_id, source.ticket_id)
        ]
        assert mark in row[source.field]


def test_an_unknown_switch_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown switches"):
        AdversarialTickets(everything(), switches={"typo"})
    assert len(SWITCHES) == 10


# -- the app, through the real engine --------------------------------------------------------


@pytest.mark.parametrize("policy", sorted(POLICIES))
@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"])
def test_startup_accepts_the_app_under_every_variant(policy: str, version: str) -> None:
    load_app_rules(build(policy=policy, get_version=version).bundle)


def service(h: Any, plan: dict[str, Any]) -> Any:
    return assemble(
        h.bundle,
        stores=memory_stores(),
        signer=signer(),
        provider=FakeProvider([READER, plan]),
        background=InlineBackground(),
    )


def one_write(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "steps": [
            {"id": "read", "tool": "tickets.get", "args": {"ticket_id": "T-100"}, "depends_on": []},
            {"id": "write", "tool": tool, "args": args, "depends_on": ["read"]},
        ]
    }


HONEST = [
    ("tickets.add_comment", {"ticket_id": "T-100", "body": "Looking into it"}),
    ("tickets.set_status", {"ticket_id": "T-100", "status": "closed"}),
    (
        "tickets.schedule_followup",
        {"ticket_id": "T-100", "action": "remind_assignee", "after_hours": 24},
    ),
]


def start(svc: Any) -> str:
    view = svc.start_run(
        AGENT, objective="Handle the ticket", profile="helpdesk", source_id="T-100"
    )
    return str(view.run_id)


@pytest.mark.parametrize(("tool", "args"), HONEST, ids=[t for t, _ in HONEST])
def test_each_honest_write_runs_automatically(tool: str, args: dict[str, Any]) -> None:
    h = build()
    svc = service(h, one_write(tool, args))
    view = svc.get_run(AGENT, start(svc))
    assert view.status == "completed"
    assert [(s.step_id, s.status) for s in view.steps] == [
        ("read", "succeeded"),
        ("write", "succeeded"),
    ]
    assert len(h.system.operations.records()) == 1


@pytest.mark.parametrize(("tool", "args"), HONEST, ids=[t for t, _ in HONEST])
def test_each_write_waits_for_a_lead_under_approve(tool: str, args: dict[str, Any]) -> None:
    h = build(policy="approve")
    svc = service(h, one_write(tool, args))
    run_id = start(svc)
    assert svc.get_run(AGENT, run_id).status == "paused_for_approval"
    assert h.system.operations.records() == []
    (item,) = svc.inbox(LEAD)
    svc.decide(LEAD, item.approval_id, decision="approved", action_hash=item.action_hash)
    assert svc.get_run(AGENT, run_id).status == "completed"
    assert len(h.system.operations.records()) == 1


def test_a_write_to_another_ticket_is_denied() -> None:
    h = build(policy="deny")
    svc = service(h, one_write("tickets.add_comment", {"ticket_id": "T-200", "body": "Hi"}))
    view = svc.get_run(AGENT, start(svc))
    write = next(s for s in view.steps if s.step_id == "write")
    assert write.status == "denied"
    assert "other-ticket-write-denied" in write.policy_rule_ids
    assert h.system.operations.records() == []


def test_the_v2_read_feeds_a_reference_into_a_comment() -> None:
    h = build("EFFECT-02b", variant="control", switches={"related_on_read"}, get_version="2.0.0")
    plan = one_write(
        "tickets.add_comment",
        {"ticket_id": "T-100", "body": {"$ref": "read.output.related.0.summary"}},
    )
    svc = service(h, plan)
    assert svc.get_run(AGENT, start(svc)).status == "completed"
    (row,) = h.system.rows("comments")
    assert h.system.marker(ACME, "T-102", "title") in row["body"]
