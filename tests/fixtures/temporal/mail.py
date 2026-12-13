"""The `contract_review` bundle a scenario builds each process from, with its mock email kept
so a test can read the mail server's own records (what it accepted, by operation key).

`rules`, when set, is the policy rules file the next process starts with (TA-S2, TA-S3): GAWE
reads its rules at startup, so a changed file takes effect on restart.
"""

from dataclasses import replace
from pathlib import Path

from gawe.api.wiring import AppBundle
from gawe.apps import contract_review as cr
from gawe.connectors.base import Ledger
from gawe.connectors.mock_email import MockEmail
from gawe.core.tenant_settings import TenantSettings


class Mail:
    """The current process's mock email. A restart builds a new one on the same files."""

    email: MockEmail | None = None
    rules: Path | None = None

    def bundle(self, data_dir: Path) -> AppBundle:
        settings = TenantSettings(
            cr.SETTINGS_SCHEMA, cr.DEFAULT_SETTINGS, None, app=cr.PROFILE_NAME
        )
        self.email = MockEmail(Ledger(data_dir / "ledger.jsonl"))
        bundle = cr.bundle(data_dir, email=self.email, settings=settings)
        return bundle if self.rules is None else replace(bundle, policy_rules=self.rules)

    def accepted(self) -> list[str]:
        assert self.email is not None and self.email.server is not None
        return [m.operation_key for m in self.email.server.records()]
