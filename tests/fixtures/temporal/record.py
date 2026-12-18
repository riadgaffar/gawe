"""The causal record (design D4): what happened, in what order, numbered from one counter.

Sequence numbers, not clocks, decide order: two entries written by different threads are ordered
by when each took the lock. The test writes `authority.changed`, `stop.sent`, `stop.returned`
and the process entries; `instrument.py` and `cancel.py` write the rest, from inside the server.
"""

import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from tests.fixtures.temporal import HarnessFault

KINDS = frozenset(
    {
        "authority.changed",
        "process.stopped",
        "process.started",
        # S2
        "stop.sent",
        "stop.arrived",
        "stop.committed",
        "stop.returned",
        "decision.started",
        "decision.made",
        "step.claimed",
        "target.invoked",
        "target.accepted",
        "readback.observed",
        # M39 S6: a cancel's registration and every admission, both inside the cancel gate
        "stop.registered",
        "admitted",
    }
)


@dataclass(frozen=True)
class Entry:
    seq: int
    kind: str
    data: Mapping[str, Any] = field(default_factory=dict)


class CausalRecord:
    def __init__(self) -> None:
        self._lock = threading.Condition()
        self._entries: list[Entry] = []

    def append(self, kind: str, **data: Any) -> Entry:
        if kind not in KINDS:
            raise ValueError(f"unknown causal record entry {kind!r}")
        with self._lock:
            entry = Entry(len(self._entries) + 1, kind, dict(data))
            self._entries.append(entry)
            self._lock.notify_all()
            return entry

    def wait_for(self, kind: str, timeout: float, **match: Any) -> Entry:
        """The first matching entry, waiting up to `timeout` for one to be written."""
        with self._lock:
            found = self._lock.wait_for(lambda: self._match(kind, match), timeout)
        if not found:
            raise HarnessFault(f"no {kind} {match} within {timeout}s")
        return found

    def _match(self, kind: str, match: Mapping[str, Any]) -> Entry | None:
        for e in self._entries:
            if e.kind == kind and all(e.data.get(k) == v for k, v in match.items()):
                return e
        return None

    def entries(self, kind: str | None = None, **match: Any) -> list[Entry]:
        """Entries in order, optionally of one kind and with matching data fields."""
        with self._lock:
            found = list(self._entries)
        return [
            e
            for e in found
            if (kind is None or e.kind == kind)
            and all(e.data.get(k) == v for k, v in match.items())
        ]

    def last(self, kind: str, **match: Any) -> Entry | None:
        found = self.entries(kind, **match)
        return found[-1] if found else None
