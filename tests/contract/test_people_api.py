"""M33 S4 on Postgres: the people routes (D8). Who may call each; members are the tenant's
people, never its services; a proposal answers with its change, its preview and its run (201) or
the applied change (202); a refusal is its code only, never an email, and another tenant's
person looks exactly like nobody; the history filters; a people approval shows the change as
typed fields with nothing free text."""

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from gawe.api.app import create_app  # noqa: E402
from gawe.api.auth import SERVICE, AuthError, Identity  # noqa: E402
from gawe.api.background import InlineBackground  # noqa: E402
from gawe.api.wiring import assemble, postgres_stores  # noqa: E402
from gawe.apps import contract_review as cr  # noqa: E402
from gawe.llm.fake import FakeProvider  # noqa: E402
from tests.contract.test_people_changes_postgres import DEFAULT, Tenant, make_tenant  # noqa: E402
from tests.helpers import signer  # noqa: E402


class Api:
    def __init__(self, pg_engine: Any, tmp_path: Path) -> None:
        self.engine = pg_engine
        self.service = assemble(
            cr.bundle(tmp_path),
            stores=postgres_stores(pg_engine, people=True),
            signer=signer(),
            provider=FakeProvider([]),
            background=InlineBackground(),
        )
        self.tokens: dict[str, Identity] = {}
        self.http = TestClient(create_app(service=self.service, authenticator=self))

    # The authenticator: each test tenant's people get a token named after them.
    def authenticate(self, token: str | None) -> Identity:
        try:
            return self.tokens[token or ""]
        except KeyError:
            raise AuthError("unknown") from None

    def tenant(self) -> Tenant:
        t = make_tenant(self.engine)
        for name, (roles, _status, kind) in DEFAULT.items():
            self.tokens[f"{t.id}:{name}"] = Identity(
                t.id, t[name], frozenset(roles), kind=SERVICE if kind == "service" else "person"
            )
        return t

    def call(self, method: str, path: str, t: Tenant, who: str, body: Any = None) -> Any:
        return self.http.request(
            method, path, headers={"Authorization": f"Bearer {t.id}:{who}"}, json=body
        )


@pytest.fixture
def api(pg_engine: Any, tmp_path: Path) -> Api:
    return Api(pg_engine, tmp_path)


def grant(api: Api, t: Tenant, subject: str, *add: str, who: str = "adm") -> Any:
    return api.call(
        "POST",
        "/v1/people/changes",
        t,
        who,
        {"kind": "roles", "user_id": t[subject], "add": list(add)},
    )


# -- who may call what -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "read", "propose"),
    [("adm", 200, 201), ("sec", 200, 403), ("tgt", 403, 403), ("svc", 403, 403)],
)
def test_roles_per_route(api: Api, who: str, read: int, propose: int) -> None:
    t = api.tenant()
    assert api.call("GET", "/v1/people/members", t, who).status_code == read
    assert api.call("GET", "/v1/people/changes", t, who).status_code == read
    assert grant(api, t, "tgt", "legal_reviewer", who=who).status_code == propose


def test_members_are_the_tenants_people(api: Api) -> None:
    t, other = api.tenant(), api.tenant()
    members = api.call("GET", "/v1/people/members", t, "sec").json()
    assert {m["user_id"] for m in members} == {t[n] for n in ("adm", "sec", "sec2", "tgt")}
    (target,) = [m for m in members if m["user_id"] == t["tgt"]]
    assert target["roles"] == ["case_manager"] and target["status"] == "active"
    assert target["email"] == t.email("tgt") and target["linked"] is False
    assert not {m["user_id"] for m in members} & set(other.ids.values())
    # Newest first: someone added later leads the list.
    with api.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE users SET created_at = now() + interval '1 minute' "
                "WHERE id = CAST(:u AS uuid)"
            ),
            {"u": t["sec2"]},
        )
    assert api.call("GET", "/v1/people/members", t, "sec").json()[0]["user_id"] == t["sec2"]


# -- proposing ---------------------------------------------------------------------------------


def test_a_grant_answers_201_with_its_run_and_preview(api: Api) -> None:
    t = api.tenant()
    answer = grant(api, t, "tgt", "legal_reviewer")
    assert answer.status_code == 201
    body = answer.json()
    assert body["change"]["state"] == "proposed" and body["change"]["needs_approval"]
    assert body["run"]["run_id"] == body["change"]["run_id"]
    assert body["run"]["status"] == "paused_for_approval"
    preview = body["preview"]
    assert preview["roles_before"] == ["case_manager"]
    assert preview["roles_after"] == ["case_manager", "legal_reviewer"]
    assert preview["reads_every_run"] is False
    (use,) = preview["added_roles"]
    assert use["role"] == "legal_reviewer"
    assert {a["rule_id"] for a in use["approves"]} >= {"external-email-needs-legal"}
    assert all(a["reason"] for a in use["approves"])


def test_a_removal_answers_202_applied(api: Api) -> None:
    t = api.tenant()
    answer = api.call(
        "POST",
        "/v1/people/changes",
        t,
        "adm",
        {"kind": "roles", "user_id": t["tgt"], "remove": ["case_manager"]},
    )
    assert answer.status_code == 202
    body = answer.json()
    assert body["run"] is None and body["change"]["state"] == "applied"
    assert body["preview"]["roles_before"] == ["case_manager"]
    assert body["preview"]["roles_after"] == []
    assert body["preview"]["added_roles"] == []


def test_an_invite_says_the_person_would_read_every_run(api: Api) -> None:
    t = api.tenant()
    answer = api.call(
        "POST",
        "/v1/people/changes",
        t,
        "adm",
        {"kind": "invite", "email": t.email("new"), "name": "New Person", "add": ["case_manager"]},
    )
    assert answer.status_code == 201
    body = answer.json()
    assert body["change"]["subject"] is None and body["change"]["email"] == t.email("new")
    assert body["preview"]["roles_before"] == [] and body["preview"]["reads_every_run"] is True


# -- refusals ----------------------------------------------------------------------------------


def test_another_tenants_person_looks_like_nobody(api: Api) -> None:
    t, other = api.tenant(), api.tenant()
    theirs = grant(api, t, "tgt", "legal_reviewer")

    # Swap in the other tenant's user id, then a made-up one: the same answer, byte for byte.
    def ask(user_id: str) -> Any:
        return api.call(
            "POST",
            "/v1/people/changes",
            t,
            "adm",
            {"kind": "roles", "user_id": user_id, "add": ["legal_reviewer"]},
        )

    assert theirs.status_code == 201
    foreign, unknown = ask(other["tgt"]), ask("00000000-0000-0000-0000-00000000dead")
    assert foreign.status_code == unknown.status_code == 422
    assert foreign.json() == unknown.json()
    assert foreign.json()["error"]["code"] == "unknown_person"


def test_refusals_are_codes_without_emails(api: Api) -> None:
    t = api.tenant()
    email = t.email("new")
    first = api.call("POST", "/v1/people/changes", t, "adm", {"kind": "invite", "email": email})
    assert first.status_code == 201
    again = api.call("POST", "/v1/people/changes", t, "adm", {"kind": "invite", "email": email})
    assert again.status_code == 409
    assert again.json()["error"] == {"code": "invite_pending", "message": "invite_pending"}
    bad = api.call(
        "POST", "/v1/people/changes", t, "adm", {"kind": "invite", "email": "not-an-email"}
    )
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "bad_email"
    nothing = grant(api, t, "tgt", "case_manager")
    assert nothing.status_code == 422 and nothing.json()["error"]["code"] == "no_change"
    for answer in (again, bad, nothing):
        assert "@" not in answer.text


# -- history -------------------------------------------------------------------------------------


def test_the_history_filters_by_person_and_state(api: Api) -> None:
    t, other = api.tenant(), api.tenant()
    pending = grant(api, t, "tgt", "legal_reviewer").json()["change"]
    applied = api.call(
        "POST",
        "/v1/people/changes",
        t,
        "adm",
        {"kind": "roles", "user_id": t["sec2"], "remove": ["security_admin"]},
    ).json()["change"]
    grant(api, other, "tgt", "legal_reviewer")

    def ids(query: str) -> list[str]:
        answer = api.call("GET", f"/v1/people/changes{query}", t, "sec")
        assert answer.status_code == 200
        return [c["change_id"] for c in answer.json()]

    assert ids("") == [applied["change_id"], pending["change_id"]]  # newest first, tenant only
    assert ids(f"?subject={t['tgt']}") == [pending["change_id"]]
    assert ids("?state=applied") == [applied["change_id"]]
    assert ids("?subject=not-a-uuid") == []
    assert api.call("GET", "/v1/people/changes?state=done", t, "sec").status_code == 422
    one = api.call("GET", f"/v1/people/changes/{pending['change_id']}", t, "sec")
    assert one.status_code == 200 and one.json() == pending
    for missing in (other_change_id(api, other), "not-a-uuid"):
        assert api.call("GET", f"/v1/people/changes/{missing}", t, "sec").status_code == 404


def other_change_id(api: Api, other: Tenant) -> str:
    return str(api.call("GET", "/v1/people/changes", other, "sec").json()[0]["change_id"])


# -- the approval --------------------------------------------------------------------------------


def test_a_people_approval_shows_the_change_as_typed_fields(api: Api) -> None:
    t = api.tenant()
    change = grant(api, t, "tgt", "legal_reviewer").json()["change"]
    inbox = api.call("GET", "/v1/approvals", t, "sec").json()
    (item,) = [i for i in inbox if i["run_id"] == change["run_id"]]
    assert item["tool"] == "gawe.people.apply" and item["approver_role"] == "security_admin"
    assert item["free_text_fields"] == []
    typed = {f["path"]: f["value"] for f in item["typed_fields"]}
    assert typed["change_id"] == change["change_id"] and typed["kind"] == "roles"
    assert typed["subject"] == t["tgt"] and typed["roles_added"] == ["legal_reviewer"]
    assert typed["base_revision"] == change["base_revision"]
    shown = item["preparation"]["people_change"]
    assert shown["email"] == t.email("tgt") and shown["subject"] == t["tgt"]
    assert shown["roles_before"] == ["case_manager"]
    assert shown["roles_after"] == ["case_manager", "legal_reviewer"]
    assert shown["proposed_by"] == t["adm"]
    decided = api.call(
        "POST",
        f"/v1/approvals/{item['approval_id']}/decision",
        t,
        "sec",
        {"decision": "approved", "action_hash": item["action_hash"]},
    )
    assert decided.status_code == 200
    done = api.call("GET", f"/v1/people/changes/{change['change_id']}", t, "adm").json()
    assert done["state"] == "applied"
