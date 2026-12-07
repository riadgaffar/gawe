"""What contract review needs from a contract system (M31): the mock, or a real one.

`MockCLM` and `SalesforceCLM` both provide this. The app reads contracts, their revisions and
deal values; it writes and restores the rating through the system's own guarded operation; and it
reads each operation back by GAWE's key. A system declares in `GUARANTEES` only what it has
proved for each write (M22); a write without them is prepare-only.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any, ClassVar, Protocol

from gawe.connectors.credentials import Credential
from gawe.core.record_changes import SnapshotSpec


class OperationLog(Protocol):
    def read(self, key: str, now: datetime) -> dict[str, Any] | None: ...


class ObservedRecords(Protocol):
    observation_spec: SnapshotSpec | None


class ContractSystem(Protocol):
    OPERATIONS: ClassVar[Mapping[str, str]]

    @property
    def GUARANTEES(self) -> Mapping[tuple[str, str], frozenset[str]]: ...  # noqa: N802

    @property
    def operations(self) -> OperationLog: ...

    @property
    def legacy_operations(self) -> OperationLog: ...

    @property
    def contracts(self) -> ObservedRecords: ...

    def authorize(self, credential: Credential, operation: str) -> None: ...

    def get_contract(self, contract_id: str) -> dict[str, Any]: ...

    def current_contract(self, contract_id: str) -> tuple[dict[str, Any], str]: ...

    def current_assessment(self, contract_id: str) -> tuple[dict[str, str] | None, str]: ...

    def contract_version(self, contract_id: str) -> str: ...

    def contract_ids(self) -> list[str]:
        """The inventory visible to this connector; coverage never invents missing records."""
        ...

    def deal_values(self) -> dict[str, float]: ...

    def set_assessment(
        self, key: str, contract_id: str, risk_level: str, summary: str, *, contract_version: str
    ) -> dict[str, Any]: ...

    def restore_assessment(
        self,
        key: str,
        contract_id: str,
        prior: Mapping[str, str] | None,
        *,
        contract_version: str,
    ) -> dict[str, Any]: ...
