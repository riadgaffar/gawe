"""The cancel gate on Postgres (M39 D7): a session advisory lock on the run, shared or
exclusive, held on a dedicated connection for one admission, decision, terminal transition or
registration.

Postgres releases a session's advisory locks when its connection ends, so a crashed holder
can't keep a run locked. A lock that can't be released explicitly (the connection broke) has its
connection discarded instead of returned to the pool, which ends the session and the lock.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Engine, text

from gawe.core.cancel import AdmissionKind, Held, run_key

# One key space per purpose: the run's id under a name no other advisory lock uses.
_KEY = "gawe.cancel_gate.v1:"
_SHARED = text("SELECT pg_advisory_lock_shared(hashtextextended(:key, 0))")
_UNSHARED = text("SELECT pg_advisory_unlock_shared(hashtextextended(:key, 0))")
_EXCLUSIVE = text("SELECT pg_advisory_lock(hashtextextended(:key, 0))")
_UNEXCLUSIVE = text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))")


class PostgresCancelGate:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._held = Held()

    @contextmanager
    def _hold(self, run_id: str, lock: Any, unlock: Any) -> Iterator[None]:
        key = _KEY + run_key(run_id)  # one lock per run, however its id is spelled
        with self._held.entering(run_id):
            conn = self._engine.connect()
            try:
                conn.execute(lock, {"key": key})
                conn.commit()
                try:
                    yield
                finally:
                    try:
                        conn.execute(unlock, {"key": key})
                        conn.commit()
                    except Exception:
                        conn.invalidate()  # closing the session releases the lock
                        raise
            finally:
                conn.close()

    def shared(self, run_id: str) -> Any:
        return self._hold(run_id, _SHARED, _UNSHARED)

    def exclusive(self, run_id: str) -> Any:
        return self._hold(run_id, _EXCLUSIVE, _UNEXCLUSIVE)

    def admitted(self, run_id: str, kind: AdmissionKind, **what: Any) -> None:
        return None
