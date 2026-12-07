"""Coverage from actual read-back records, against memory and a throwaway Postgres schema."""

import io
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from gawe.admin.__main__ import run as admin_run
from gawe.admin.coverage import report
from gawe.api.auth import Identity
from gawe.api.background import InlineBackground
from gawe.api.errors import BadRequestError
from gawe.api.wiring import assemble, memory_stores, postgres_stores
from gawe.apps import contract_review as app
from gawe.connectors.base import Ledger
from gawe.connectors.mock_clm import MockCLM
from gawe.llm.fake import FakeProvider
from tests.contract.conftest import ALICE, TENANT
from tests.helpers import signer


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_coverage_after_confirmed_write_then_refused_start(
    backend: str, request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = request.getfixturevalue("pg_engine") if backend == "postgres" else None
    stores = postgres_stores(engine) if engine is not None else memory_stores()
    clm = MockCLM.from_seed(app.HERE / "samples/clm_seed.json", Ledger(tmp_path / "ledger.jsonl"))
    now = datetime(2026, 12, 5, tzinfo=UTC)
    findings = {"parties": [], "risk_level": "medium", "flagged_clauses": [], "summary": "Review"}
    plan: dict[str, Any] = {
        "steps": [
            {
                "id": "rating",
                "tool": "crm.write_assessment",
                "depends_on": [],
                "args": {"contract_id": "C-1001", "risk_level": "medium", "summary": "Review"},
            }
        ]
    }
    service = assemble(
        app.bundle(tmp_path, clm=clm, documents="source"),
        stores=stores,
        signer=signer(),
        provider=FakeProvider([findings, plan]),
        background=InlineBackground(),
        clock=lambda: now,
    )
    who = Identity(TENANT, ALICE, frozenset({"case_manager"}))
    service.start_run(who, objective="Review", profile="contract_review", source_id="C-1001")
    first = report(clm, stores, TENANT)
    assert first.contracts[0].rating is not None
    assert first.contracts[0].rating.level == "medium"
    now += timedelta(hours=1)
    clm.documents.unlink("C-1001", clm.documents.select("C-1001").document_id)
    with pytest.raises(BadRequestError, match="document_not_found"):
        service.start_run(who, objective="Review", profile="contract_review", source_id="C-1001")
    result = report(clm, stores, TENANT)
    assert result.accepted == 1 and result.refused == {"document_not_found": 1}
    assert result.refusal_rate == 0.5 and result.contracts[0].unresolved
    assert result.contracts[0].rating == first.contracts[0].rating
    assert sum(row.never_tried for row in result.contracts) == 3
    if engine is not None:
        monkeypatch.setenv("GAWE_DEMO_DIR", str(tmp_path))
        monkeypatch.setenv("GAWE_CLM", "mock")
        out = io.StringIO()
        assert (
            admin_run(
                ["coverage", "--tenant", "store-tests", "--since", "2026-12-05"],
                engine=engine,
                out=out,
            )
            == 0
        )
        text = out.getvalue()
        assert "refusal rate=50.0%" in text and "medium" in text and "unresolved" in text
        assert "API source starts only" in text and "never tried (API)=3" in text
        assert "Contract clause" not in text and "Review" not in text


def test_coverage_needs_a_tenant_when_several_share_the_inventory(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The contract system isn't divided by tenant: without --tenant, every tenant would list
    every contract, most as never tried."""
    from sqlalchemy import text

    engine = request.getfixturevalue("pg_engine")
    monkeypatch.setenv("GAWE_DEMO_DIR", str(tmp_path))
    monkeypatch.setenv("GAWE_CLM", "mock")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO tenants (id, name) VALUES "
                "('00000000-0000-0000-0000-0000000000c9', 'coverage-second')"
            )
        )
    try:
        out = io.StringIO()
        assert admin_run(["coverage"], engine=engine, out=out) == 2
        assert "name one with --tenant" in out.getvalue()
        out = io.StringIO()
        assert admin_run(["coverage", "--tenant", "store-tests"], engine=engine, out=out) == 0
        assert "never tried (API)" in out.getvalue()
    finally:
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM tenants WHERE id = '00000000-0000-0000-0000-0000000000c9'")
            )
