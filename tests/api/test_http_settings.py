"""M30 S4: settings, proposals and their dry runs over HTTP.

Admins and security approvers read a tenant's settings; only an admin proposes. A proposal that
fails the app's schema is a 422 naming each field and the kind of problem, never the value, and
nothing is stored. Another tenant's proposal is not found. The approval for a settings run shows
was and now and the dry run; the decision uses the ordinary decision route.
"""

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from gawe.api.app import create_app  # noqa: E402
from gawe.api.auth import Identity, TokenAuthenticator, hash_token, new_token  # noqa: E402
from gawe.api.background import InlineBackground  # noqa: E402
from gawe.api.wiring import assemble, memory_stores  # noqa: E402
from gawe.apps import contract_review as cr  # noqa: E402
from gawe.llm.fake import FakeProvider  # noqa: E402
from tests.flow import Clock  # noqa: E402
from tests.helpers import signer  # noqa: E402

PEOPLE = {
    "dana": Identity("t1", "dana", frozenset({"admin"})),
    "sam": Identity("t1", "sam", frozenset({"security_admin"})),
    "alice": Identity("t1", "alice", frozenset({"case_manager"})),
    "other": Identity("t2", "olga", frozenset({"admin", "security_admin"})),
}
TOKENS = {key: new_token() for key in PEOPLE}


class Api:
    def __init__(self, tmp_path: Path) -> None:
        self.clock, self.stores, self.path = Clock(), memory_stores(), tmp_path
        self.http = TestClient(create_app(service=self.start(), authenticator=self.auth()))

    def start(self) -> Any:
        self.service = assemble(
            cr.bundle(self.path),
            stores=self.stores,
            signer=signer(),
            provider=FakeProvider([]),
            background=InlineBackground(),
            clock=self.clock,
        )
        return self.service

    @staticmethod
    def auth() -> TokenAuthenticator:
        return TokenAuthenticator({hash_token(TOKENS[k]): who for k, who in PEOPLE.items()})

    def as_(self, who: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {TOKENS[who]}"}

    def get(self, path: str, who: str) -> Any:
        return self.http.get(path, headers=self.as_(who))

    def post(self, path: str, who: str, body: Any) -> Any:
        return self.http.post(path, headers=self.as_(who), json=body)

    def propose(self, who: str = "dana", **changes: Any) -> Any:
        values = {**dict(cr.DEFAULT_SETTINGS), **changes}
        return self.post(
            "/v1/settings/proposals", who, {"app": "contract_review", "settings": values}
        )


def test_admins_and_security_approvers_read_the_settings(tmp_path: Path) -> None:
    api = Api(tmp_path)
    for who in ("dana", "sam"):
        body = api.get("/v1/settings", who).json()
        assert body["app"] == "contract_review" and body["active"]["version"] == 1
        assert body["active"]["settings"] == dict(cr.DEFAULT_SETTINGS)
        assert body["schema"]["additionalProperties"] is False
        assert [v["version"] for v in body["versions"]] == [1]
    assert api.get("/v1/settings", "alice").status_code == 403


def test_a_proposal_starts_its_run_and_carries_its_dry_run(tmp_path: Path) -> None:
    api = Api(tmp_path)
    reply = api.propose(large_deal_threshold=250000)
    assert reply.status_code == 201
    body = reply.json()
    assert (body["proposal"]["version"], body["proposal"]["state"]) == (2, "proposed")
    assert body["proposal"]["base_version"] == 1 and body["proposal"]["proposed_by"] == "dana"
    assert body["run_status"] == "paused_for_approval" and body["run_id"]
    assert body["dry_run"]["window_days"] == 7 and "note" in body["dry_run"]
    again = api.get("/v1/settings/proposals/2", "sam").json()
    assert again == body
    versions = api.get("/v1/settings", "dana").json()["versions"]
    assert [v["version"] for v in versions] == [2, 1]  # newest first

    # The settings run's approval shows was and now and the dry run; the run view its version.
    (item,) = api.get("/v1/approvals", "sam").json()
    change = item["preparation"]["settings_change"]
    assert change["was"]["large_deal_threshold"] == 100000
    assert change["now"]["large_deal_threshold"] == 250000
    assert change["dry_run"] == body["dry_run"]
    decided = api.post(
        f"/v1/approvals/{item['approval_id']}/decision",
        "sam",
        {"decision": "approved", "action_hash": item["action_hash"]},
    )
    assert decided.status_code == 200
    applied = api.get("/v1/settings/proposals/2", "dana").json()
    assert (applied["proposal"]["state"], applied["run_status"]) == ("active", "completed")
    run = api.get(f"/v1/runs/{body['run_id']}", "dana").json()
    assert run["settings_version"] == 1 and run["profile"] == "settings"


def test_only_an_admin_proposes(tmp_path: Path) -> None:
    api = Api(tmp_path)
    for who in ("sam", "alice"):
        assert api.propose(who, large_deal_threshold=250000).status_code == 403


def test_bad_values_are_a_422_with_fields_and_no_values(tmp_path: Path) -> None:
    api = Api(tmp_path)
    reply = api.propose(large_deal_threshold=-7, internal_domains="acme.example", extra=1)
    assert reply.status_code == 422
    error = reply.json()["error"]
    assert error["code"] == "settings_invalid"
    assert {(d["field"], d["problem"]) for d in error["details"]} == {
        ("large_deal_threshold", "minimum"),
        ("internal_domains", "type"),
        ("(top level)", "additionalProperties"),
    }
    text = json.dumps(reply.json())
    assert "-7" not in text and "acme.example" not in text
    assert [v["version"] for v in api.get("/v1/settings", "dana").json()["versions"]] == [1]


def test_an_unknown_app_and_a_malformed_body_are_refused(tmp_path: Path) -> None:
    api = Api(tmp_path)
    values = dict(cr.DEFAULT_SETTINGS)
    unknown = api.post("/v1/settings/proposals", "dana", {"app": "it_access", "settings": values})
    assert unknown.status_code == 404
    malformed = api.post("/v1/settings/proposals", "dana", {"app": "contract_review"})
    assert malformed.status_code == 422 and malformed.json()["error"]["code"] == "validation_error"


def test_another_tenants_proposal_is_not_found(tmp_path: Path) -> None:
    api = Api(tmp_path)
    assert api.propose(large_deal_threshold=250000).status_code == 201
    assert api.get("/v1/settings/proposals/2", "other").status_code == 404
    assert api.get("/v1/settings/proposals/1", "dana").status_code == 404  # the seed isn't one
    other = api.get("/v1/settings", "other").json()
    assert [v["version"] for v in other["versions"]] == [1]


def test_a_proposal_a_crash_left_without_a_run_is_rejected_at_startup(tmp_path: Path) -> None:
    api = Api(tmp_path)
    store = api.stores.settings
    api.service._settings.settings.active_version("t1")
    store.propose(
        "t1",
        "contract_review",
        {**dict(cr.DEFAULT_SETTINGS), "large_deal_threshold": 1},
        base_version=1,
        proposed_by="dana",
        dry_run=None,
        now=api.clock(),
    )
    api.start().recover_interrupted()
    pending = store.get("t1", "contract_review", 2)
    assert pending is not None and pending.state == "proposed"  # too recent: another process?
    api.clock.advance(minutes=6)
    api.start().recover_interrupted()
    settled = store.get("t1", "contract_review", 2)
    assert settled is not None and settled.state == "rejected" and settled.decided_by is None


def test_a_proposal_whose_run_exists_is_repaired_not_rejected(tmp_path: Path) -> None:
    api = Api(tmp_path)
    changes = api.service._settings
    proposal, run = changes.propose(
        PEOPLE["dana"],
        {**dict(cr.DEFAULT_SETTINGS), "large_deal_threshold": 1},
        lambda **kw: api.service._orch.start_run(**kw),
    )
    # Simulate the crash between creating the run and recording it.
    versions = api.stores.settings._versions[("t1", "contract_review")]  # type: ignore[attr-defined]
    versions[1] = versions[1].model_copy(update={"run_id": None})
    api.clock.advance(minutes=6)
    api.start().recover_interrupted()
    repaired = api.stores.settings.get("t1", "contract_review", proposal.version)
    assert repaired is not None and (repaired.state, repaired.run_id) == ("proposed", run.run_id)
    assert api.clock() - repaired.created_at >= timedelta(minutes=6)
