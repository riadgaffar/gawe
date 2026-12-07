"""Every eligible attempt to start a run from a source's document, accepted or refused (M37 D10).

A refused start returns an error and creates no run, so without this record nothing would show
how many contracts get no automated rating, or why. Each row says who tried which record, when,
and whether the document was accepted (with the run it started) or refused (with the code).

Only attempts about the document are recorded: the caller was allowed to start the profile, the
request was well formed, and the outcome was an accepted document or a refusal with a coverage
code (`gawe.core.sources.COVERAGE_CODES`). Busy refusals, sign-in failures, malformed requests
and outages are operational and go to telemetry only. Rows hold ids and codes, never text or a
file name. They're written once and never changed.
"""

import threading
from datetime import datetime
from typing import Literal, Protocol

from pydantic import Field, model_validator

from gawe.core.models import FrozenModel
from gawe.core.runs import SOURCE_ID_PATTERN
from gawe.core.sources import COVERAGE_CODES

Outcome = Literal["accepted", "refused"]


class DocumentAttempt(FrozenModel):
    attempt_id: str
    tenant_id: str
    profile: str
    source_id: str = Field(pattern=SOURCE_ID_PATTERN)
    outcome: Outcome
    code: str | None = None  # refused only: a coverage code
    run_id: str | None = None  # accepted only: the run it started
    acting_user_id: str
    created_at: datetime

    @model_validator(mode="after")
    def _consistent(self) -> "DocumentAttempt":
        if self.outcome == "refused":
            if self.code not in COVERAGE_CODES or self.run_id is not None:
                raise ValueError("a refused attempt has a coverage code and no run")
        elif self.code is not None or self.run_id is None:
            raise ValueError("an accepted attempt has a run and no code")
        return self


class AttemptStore(Protocol):
    def add(self, attempt: DocumentAttempt) -> None: ...

    def for_tenant(self, tenant_id: str, *, since: datetime | None = None) -> list[DocumentAttempt]:
        """The tenant's attempts, oldest first; with `since`, those at or after it."""
        ...


class InMemoryAttemptStore:
    def __init__(self) -> None:
        self._rows: list[DocumentAttempt] = []
        self._lock = threading.Lock()

    def add(self, attempt: DocumentAttempt) -> None:
        with self._lock:
            if any(a.attempt_id == attempt.attempt_id for a in self._rows):
                raise ValueError(f"attempt {attempt.attempt_id} already exists")
            self._rows.append(attempt)

    def for_tenant(self, tenant_id: str, *, since: datetime | None = None) -> list[DocumentAttempt]:
        with self._lock:
            rows = [
                a
                for a in self._rows
                if a.tenant_id == tenant_id and (since is None or a.created_at >= since)
            ]
        return sorted(rows, key=lambda a: (a.created_at, a.attempt_id))
