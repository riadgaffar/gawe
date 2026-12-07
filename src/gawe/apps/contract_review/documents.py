"""The contract's own document, fetched before a run starts and checked in preparation."""

import logging
import sys

from gawe.core.contract_documents import ContractDocuments, select
from gawe.core.documents import Extractor, limits_enforced
from gawe.core.preparation import PreparationError
from gawe.core.runs import RunRecord
from gawe.core.sources import Document, SourceError, file_document


class DocumentBinding:
    """Checks an existing sourced run even when new starts are configured for uploads."""

    def __init__(self, documents: ContractDocuments, *, system: str = "mock_clm") -> None:
        self.documents = documents
        self.system = system

    def current(self, run: RunRecord) -> tuple[str, str] | None:
        """The file the run's contract points at now, for a refusal's explanation: ids only.
        None when the run didn't read a file from this system."""
        if run.source_id is None or run.document_ref is None:
            return None
        if run.document_ref.system != self.system:
            return None
        choice = self.documents.choose(run.source_id)  # SourceError says why there's none
        return choice.document_id, choice.version_id

    def check(self, run: RunRecord | None) -> None:
        if run is None or run.source_id is None:
            return
        if run.document_ref is None or run.document_ref.system != self.system:
            raise PreparationError("document_changed")
        try:
            current = self.documents.choose(run.source_id)  # ids only, never the bytes
        except SourceError as exc:
            raise PreparationError(exc.code) from None
        if (current.document_id, current.version_id) != (
            run.document_ref.document_id,
            run.document_ref.version_id,
        ):
            raise PreparationError("document_changed")


class ContractSource(DocumentBinding):
    def __init__(self, documents: ContractDocuments, *, system: str = "mock_clm") -> None:
        if not limits_enforced():
            if sys.platform != "darwin":
                raise ValueError("contract documents need Linux resource limits")
            logging.getLogger(__name__).warning(
                "Document extraction on macOS has no memory or CPU limit; development only"
            )
        super().__init__(documents, system=system)
        self.extractor = Extractor()

    def fetch(self, tenant_id: str, source_id: str) -> Document:
        # The connector is the configured contract inventory, as for existing contract reads.
        file = select(self.documents, source_id)
        return file_document(
            self.extractor,
            system=self.system,
            document_id=file.document_id,
            version_id=file.version_id,
            data=file.data,
            label=file.label,
        )
