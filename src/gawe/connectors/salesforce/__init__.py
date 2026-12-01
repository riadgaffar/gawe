"""GAWE's Salesforce connector (M31): contract records and ratings in a Developer Edition or
sandbox org. See `docs/m31-design.md` and, once S2 lands, `docs/salesforce.md`."""

from gawe.connectors.salesforce.client import SalesforceClient, SalesforceError
from gawe.connectors.salesforce.config import SalesforceConfig, SalesforceConfigError, check_host
from gawe.connectors.salesforce.connector import SalesforceCLM

__all__ = [
    "SalesforceCLM",
    "SalesforceClient",
    "SalesforceConfig",
    "SalesforceConfigError",
    "SalesforceError",
    "check_host",
]
