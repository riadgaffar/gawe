"""M34 S2: a step's decision and the approver's reason, as the run shows them.

Who decided, when and why, read by everyone who can read the run (design D2): the requester,
another person in the tenant, and a script on its own run, but not a script on someone else's run
or another tenant. GAWE's own closures carry their code in `closed_because`, never as a comment
(D3). An open run's event stream delivers the decision, so the page can refresh (D7a).
"""

import json
import threading
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from tests.api.test_http_services import Client  # noqa: E402

REASON = "Not with this vendor.\nAsk procurement first."


def decide(c: Client, decision: str, comment: str | None = None, who: str = "bob") -> Any:
    (item,) = c.http.get("/v1/approvals", headers=c.h(who)).json()
    body: dict[str, Any] = {"decision": decision, "action_hash": item["action_hash"]}
    if comment is not None:
        body["comment"] = comment
    r = c.http.post(f"/v1/approvals/{item['approval_id']}/decision", json=body, headers=c.h(who))
    assert r.status_code == 200, r.text
    return r.json()


def step(c: Client, who: str, run_id: str) -> dict[str, Any]:
    r = c.http.get(f"/v1/runs/{run_id}", headers=c.h(who))
    assert r.status_code == 200, r.text
    (mail,) = [s for s in r.json()["steps"] if s["approver_role"]]
    return dict(mail)


def test_a_rejection_and_its_reason_are_shown_to_everyone_who_can_read_the_run() -> None:
    c = Client()
    run_id = c.start("ann")
    assert step(c, "ann", run_id)["decision"] is None  # waiting: nothing decided yet
    decided = decide(c, "rejected", REASON)
    assert decided["comment"] == REASON  # the approval itself carries it too
    for reader in ("ann", "bob"):
        d = step(c, reader, run_id)["decision"]
        assert d["outcome"] == "rejected" and d["decided_by"] == "bob"
        assert d["comment"] == REASON and d["closed_because"] is None
        assert d["decided_at"]


def test_an_approval_without_a_reason_shows_who_and_when() -> None:
    c = Client()
    run_id = c.start("ann")
    decide(c, "approved")
    d = step(c, "ann", run_id)["decision"]
    assert (d["outcome"], d["decided_by"], d["comment"], d["closed_because"]) == (
        "approved",
        "bob",
        None,
        None,
    )


def test_a_script_reads_the_reason_on_its_own_run_only() -> None:
    c = Client()
    run_id = c.start("svc-a")
    decide(c, "rejected", REASON)
    assert step(c, "svc-a", run_id)["decision"]["comment"] == REASON
    # Another script in the tenant: not found, and not listed.
    assert c.http.get(f"/v1/runs/{run_id}", headers=c.h("svc-b")).status_code == 404
    listed = c.http.get("/v1/runs", headers=c.h("svc-b")).json()
    assert run_id not in [r["run_id"] for r in listed]
    # Another tenant: not found.
    assert c.http.get(f"/v1/runs/{run_id}", headers=c.h("svc-x")).status_code == 404


def test_a_closure_by_gawe_is_never_shown_as_a_persons_reason() -> None:
    c = Client()
    run_id = c.start("ann")
    assert c.http.post(f"/v1/runs/{run_id}/cancel", headers=c.h("ann")).status_code == 200
    d = step(c, "ann", run_id)["decision"]
    assert d["outcome"] == "rejected" and d["decided_by"] == "gawe.system"
    assert d["closed_because"] == "run_cancelled" and d["comment"] is None


def _stream_until_end(c: Client, who: str, run_id: str, out: list[str]) -> None:
    with c.http.stream("GET", f"/v1/runs/{run_id}/events", headers=c.h(who)) as r:
        for chunk in r.iter_text():
            out.append(chunk)


def _audit_types(chunks: list[str]) -> list[str]:
    body = "".join(chunks)
    return [
        json.loads(block.split("data: ", 1)[1])["type"]
        for block in body.split("\n\n")
        if "event: audit" in block
    ]


@pytest.mark.parametrize("action", ["decide", "cancel"])
def test_an_open_stream_delivers_the_decision_or_closure(action: str) -> None:
    # D7a, the API half: the requester's page is already streaming when bob decides or the run is
    # cancelled; the stream carries the event the page refreshes on, then the run's end.
    c = Client()
    run_id = c.start("ann")
    chunks: list[str] = []
    reader = threading.Thread(target=_stream_until_end, args=(c, "ann", run_id, chunks))
    reader.start()
    try:
        for _ in range(200):  # wait until the stream has replayed what happened so far
            if "approval.requested" in _audit_types(chunks):
                break
            threading.Event().wait(0.01)
        assert "approval.requested" in _audit_types(chunks)
        assert "approval.decided" not in _audit_types(chunks)
        if action == "decide":
            decide(c, "rejected", REASON)
        else:
            c.http.post(f"/v1/runs/{run_id}/cancel", headers=c.h("ann"))
    finally:
        reader.join(timeout=10)
    assert not reader.is_alive()
    expected = "approval.decided" if action == "decide" else "approval.closed"
    assert expected in _audit_types(chunks)
    assert REASON not in "".join(chunks)  # events carry hashes, never the reason
    d = step(c, "ann", run_id)["decision"]
    assert d["outcome"] == "rejected"
    assert (d["comment"], d["closed_because"]) == (
        (REASON, None) if action == "decide" else (None, "run_cancelled")
    )
