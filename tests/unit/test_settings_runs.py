"""M30 S1: each run reads the settings version it started with.

A tenant's version 1 is its file values or the defaults, written the first time it is read or at
startup for the tenants a file names. After that the store is the source. A new run records the
active version; every decision in it, after a pause, a restart or in the next-day review, reads
that version even when another has become active since.
"""

import json
import logging
from pathlib import Path
from typing import Any

import pytest
from tests.fixtures.fenced import fenced_intent
from tests.flow import T0
from tests.helpers import signer
from tests.unit.test_daily_review import Desk

from gawe.api.auth import Identity
from gawe.api.background import InlineBackground
from gawe.api.wiring import assemble, memory_stores
from gawe.apps import contract_review as cr
from gawe.core.maintenance import InMemoryMaintenanceStore
from gawe.core.settings_versions import InMemorySettingsVersionStore
from gawe.core.tenant_settings import SETTINGS_ENV, TenantSettings, TenantSettingsError
from gawe.demo.model import DemoModel
from gawe.demo.scenes import BY_ID

APP = "contract_review"
ALICE = Identity("t1", "alice", frozenset({"case_manager"}))
BOB = Identity("t1", "bob", frozenset({"legal_reviewer"}))
ADMIN = "dana"


def settings(tenants: dict[str, Any] | None = None) -> TenantSettings:
    return TenantSettings(cr.SETTINGS_SCHEMA, cr.DEFAULT_SETTINGS, tenants, app=APP)


def change(store: Any, tenant: str, **values: Any) -> int:
    """Propose and activate a new version over the active one, as a settings run will (S2)."""
    active = store.active(tenant, APP)
    new = store.propose(
        tenant,
        APP,
        {**active.settings, **values},
        base_version=active.version,
        proposed_by=ADMIN,
        dry_run=None,
        now=T0,
    )
    if store.jobs is None:  # a store on its own, not the engine's
        store.jobs = InMemoryMaintenanceStore()
    fence = fenced_intent(
        store.jobs, tenant_id=tenant, run_id=f"change-{new.version}", now=T0
    )  # its run's write intent (M39 D6)
    store.activate(
        tenant, APP, new.version, fence=fence, clock=lambda: T0, authorize=lambda: (None, "sam")
    )
    return int(new.version)


# --- reading versions ---------------------------------------------------------------------------


def test_a_tenant_gets_version_one_from_the_file_or_the_defaults_when_first_read() -> None:
    s, store = settings({"t2": {"large_deal_threshold": 250000}}), InMemorySettingsVersionStore()
    s.attach(store)
    assert s.active_version("t1") == 1 and s.active_version("t2") == 1
    assert s.for_tenant("t1") == dict(cr.DEFAULT_SETTINGS)
    assert s.for_tenant("t2")["large_deal_threshold"] == 250000
    t2 = store.active("t2", APP)
    assert t2 is not None and t2.settings == s.file_values("t2")


def test_without_a_store_nothing_is_versioned() -> None:
    s = settings()
    assert s.active_version("t1") is None and not s.attached
    assert s.for_tenant("t1") == dict(cr.DEFAULT_SETTINGS)


def test_the_store_is_the_source_once_a_version_is_active() -> None:
    s, store = settings(), InMemorySettingsVersionStore()
    s.attach(store)
    s.active_version("t1")
    version = change(store, "t1", large_deal_threshold=5)
    assert s.active_version("t1") == version and s.for_tenant("t1")["large_deal_threshold"] == 5
    assert s.version_values("t1", 1)["large_deal_threshold"] == cr.LARGE_DEAL_THRESHOLD


def test_a_stored_value_the_schema_refuses_fails_closed() -> None:
    s, store = settings(), InMemorySettingsVersionStore()
    s.attach(store)
    s.active_version("t1")
    change(store, "t1", large_deal_threshold=-1)  # stored without the S4 check
    with pytest.raises(TenantSettingsError, match="large_deal_threshold"):
        s.for_tenant("t1")


def test_attaching_to_a_second_store_is_refused() -> None:
    s, store = settings(), InMemorySettingsVersionStore()
    s.attach(store)
    s.attach(store)  # the same store again is fine
    with pytest.raises(TenantSettingsError, match="another store"):
        s.attach(InMemorySettingsVersionStore())


def test_what_a_caller_gets_is_still_a_copy() -> None:
    s, store = settings(), InMemorySettingsVersionStore()
    s.attach(store)
    s.for_tenant("t1")["blocked_domains"].append("x.example")
    assert "x.example" not in s.for_tenant("t1")["blocked_domains"]


# --- startup seeding (D6) -----------------------------------------------------------------------


def test_startup_seeds_the_tenants_a_file_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"tenants": {"t9": {"large_deal_threshold": 7}}}))
    monkeypatch.setenv(SETTINGS_ENV, str(path))
    stores = memory_stores()
    assemble(
        cr.bundle(tmp_path),
        stores=stores,
        signer=signer(),
        provider=DemoModel(),
        background=InlineBackground(),
    )
    t9 = stores.settings.active("t9", APP)
    assert t9 is not None and (t9.version, t9.settings["large_deal_threshold"]) == (1, 7)


def test_a_file_that_differs_from_the_active_version_is_logged_and_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"tenants": {"t9": {"large_deal_threshold": 7}}}))
    monkeypatch.setenv(SETTINGS_ENV, str(path))
    stores = memory_stores()

    def start() -> Any:
        return assemble(
            cr.bundle(tmp_path),
            stores=stores,
            signer=signer(),
            provider=DemoModel(),
            background=InlineBackground(),
        )

    start()
    change(stores.settings, "t9", large_deal_threshold=8)
    with caplog.at_level(logging.WARNING, logger="gawe.api"):
        start()  # a restart with the old file in place
    assert "tenant t9: the settings file differs" in caplog.text
    active = stores.settings.active("t9", APP)
    assert active is not None and active.settings["large_deal_threshold"] == 8


# --- a run keeps its version (D3) ---------------------------------------------------------------


class Desk2:
    """Contract review on the demo model, over memory stores that survive a restart."""

    def __init__(self, path: Path) -> None:
        self.path, self.stores = path, memory_stores()
        self.restart()

    def restart(self) -> None:
        self.svc = assemble(
            cr.bundle(self.path),
            stores=self.stores,
            signer=signer(),
            provider=DemoModel(),
            background=InlineBackground(),
        )

    def start(self, scene_id: str) -> Any:
        scene = BY_ID[scene_id]
        started = self.svc.start_run(
            ALICE, objective=scene.objective, profile=APP, document=scene.text()
        )
        return self.svc.get_run(ALICE, started.run_id)

    def approve(self, run_id: str) -> Any:
        (item,) = [i for i in self.svc.inbox(BOB) if i.run_id == run_id]
        self.svc.decide(BOB, item.approval_id, decision="approved", action_hash=item.action_hash)
        return self.svc.get_run(ALICE, run_id)


def email_step(view: Any) -> Any:
    return next(s for s in view.steps if s.tool == "email.send")


def test_a_run_keeps_its_version_across_a_pause_and_a_restart(tmp_path: Path) -> None:
    d = Desk2(tmp_path)
    paused = d.start("c1001-email-counsel")
    assert paused.status == "paused_for_approval"
    assert d.stores.runs.get(paused.run_id).settings_version == 1
    # While it waits for legal, the company makes counsel's domain internal, and the API restarts.
    assert change(d.stores.settings, "t1", internal_domains=["acme.example", "northwind.example"])
    d.restart()
    done = d.approve(paused.run_id)
    email = email_step(done)
    assert email.policy_outcome == "needs_approval"  # still version 1's internal domains
    assert "external-email-needs-legal" in email.policy_rule_ids

    later = d.start("c1001-email-counsel")
    assert d.stores.runs.get(later.run_id).settings_version == 2
    email = email_step(d.approve(later.run_id))
    assert "external-email-needs-legal" not in email.policy_rule_ids  # version 2 for a new run


def test_the_review_reads_the_runs_version_not_a_later_one(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    run_id = d.run()  # a small deal's low rating, automatic under the rules the Desk runs
    assert d.stores.runs.get(run_id).settings_version == 1
    change(d.stores.settings, "t1", large_deal_threshold=10_000)  # now a large deal
    d.review()
    assert d.reasons() == []


def test_a_run_from_before_m30_reads_the_active_version(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    run_id = d.run()
    runs = d.stores.runs
    runs._runs[run_id] = runs.get(run_id).model_copy(update={"settings_version": None})  # type: ignore[attr-defined]
    change(d.stores.settings, "t1", large_deal_threshold=10_000)
    d.review()
    assert d.reasons() == [(run_id, "rate", "inputs_changed")]
