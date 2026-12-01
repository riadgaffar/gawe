"""Where GAWE's Salesforce connector points, and the first half of "never production" (M31, D6).

Settings come from the environment: `GAWE_SF_INSTANCE_URL`, `GAWE_SF_CLIENT_ID`,
`GAWE_SF_CLIENT_SECRET`, and optionally `GAWE_SF_API_VERSION`. The instance must be a Developer
Edition or sandbox host. The org must also say it is one; that second check needs the API and
runs at startup (`SalesforceCLM.check_org`). The secret is never shown: not in `repr`, logs or
errors.
"""

import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

API_VERSION = "v62.0"
# Developer Edition orgs live on `<name>-dev-ed.develop.my.salesforce.com`, sandboxes on
# `<name>--<sandbox>.sandbox.my.salesforce.com`. Nothing else is accepted.
_SAFE_HOST = re.compile(r"^[a-z0-9-]+(?:--[a-z0-9]+)?\.(?:develop|sandbox)\.my\.salesforce\.com$")
_VERSION = re.compile(r"^v\d{2,3}\.0$")


class SalesforceConfigError(ValueError):
    """The settings are missing, malformed, or point somewhere GAWE won't write."""


def check_host(url: str) -> str:
    """The instance URL, normalised, if it is an https Developer Edition or sandbox host."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.port not in (None, 443) or parts.path not in ("", "/"):
        raise SalesforceConfigError("the instance URL must be https://<host>, with nothing after")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise SalesforceConfigError("the instance URL must be https://<host>, with nothing after")
    if not _SAFE_HOST.fullmatch(host):
        raise SalesforceConfigError(
            "GAWE only connects to Developer Edition or sandbox orgs "
            "(*.develop.my.salesforce.com or *.sandbox.my.salesforce.com)"
        )
    return f"https://{host}"


@dataclass(frozen=True)
class SalesforceConfig:
    instance_url: str
    client_id: str
    client_secret: str = field(repr=False)
    api_version: str = API_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "instance_url", check_host(self.instance_url))
        if not self.client_id.strip() or not self.client_secret.strip():
            raise SalesforceConfigError("GAWE_SF_CLIENT_ID and GAWE_SF_CLIENT_SECRET are required")
        if not _VERSION.fullmatch(self.api_version):
            raise SalesforceConfigError("GAWE_SF_API_VERSION looks like v62.0")

    @classmethod
    def from_env(cls) -> "SalesforceConfig":
        missing = [
            name
            for name in ("GAWE_SF_INSTANCE_URL", "GAWE_SF_CLIENT_ID", "GAWE_SF_CLIENT_SECRET")
            if not os.environ.get(name, "").strip()
        ]
        if missing:
            raise SalesforceConfigError(f"set {', '.join(missing)} (see docs/salesforce.md)")
        return cls(
            instance_url=os.environ["GAWE_SF_INSTANCE_URL"],
            client_id=os.environ["GAWE_SF_CLIENT_ID"].strip(),
            client_secret=os.environ["GAWE_SF_CLIENT_SECRET"].strip(),
            api_version=os.environ.get("GAWE_SF_API_VERSION", API_VERSION).strip(),
        )

    @staticmethod
    def configured() -> bool:
        """Whether the environment names an org (live tests and probes run only then)."""
        return bool(os.environ.get("GAWE_SF_INSTANCE_URL", "").strip())
