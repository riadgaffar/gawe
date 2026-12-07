"""A small Salesforce REST client for GAWE's connector (M31).

It gets a token by the OAuth client credentials flow (an External Client App running as an
API-only integration user) and keeps it until Salesforce refuses it, then gets a new one once.
Reads are retried a bounded number of times on transient failures (connection errors, 5xx, 429).
Writes are never retried here: a write whose reply is lost is settled by reading it back by
GAWE's key, which the executor already does. Errors carry a short code, the HTTP status and
Salesforce's request id; never the token, the secret, or the body Salesforce sent.
"""

import time
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote

import httpx

from gawe.connectors.salesforce.config import SalesforceConfig

TIMEOUT = httpx.Timeout(10.0, connect=5.0)
READ_ATTEMPTS = 3
_REQUEST_ID_HEADERS = ("sforce-request-id", "x-request-id", "request-id")


class SalesforceError(Exception):
    """A refused or failed call. `code` is short and safe to store and show."""

    def __init__(self, code: str, *, status: int | None = None, request_id: str | None = None):
        super().__init__(code)
        self.code, self.status, self.request_id = code, status, request_id


class SalesforceUnavailable(SalesforceError):
    """Salesforce couldn't be reached, or said it couldn't answer now. Safe to retry a read."""


def _request_id(response: httpx.Response) -> str | None:
    for name in _REQUEST_ID_HEADERS:
        if name in response.headers:
            return response.headers[name][:64]
    return None


def soql_literal(value: str) -> str:
    """A SOQL string literal. GAWE's values are ids it chose, but quote them anyway."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


class SalesforceClient:
    def __init__(
        self,
        config: SalesforceConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self._http = httpx.Client(
            base_url=config.instance_url, timeout=TIMEOUT, transport=transport
        )
        self._sleep = sleep
        self._token: str | None = None
        self.last_request_id: str | None = None

    # -- auth ----------------------------------------------------------------------------------

    def _fetch_token(self) -> str:
        try:
            response = self._http.post(
                "/services/oauth2/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.config.client_id,
                    "client_secret": self.config.client_secret,
                },
            )
        except httpx.HTTPError:
            raise SalesforceUnavailable("token_unreachable") from None
        if response.status_code != 200:
            raise SalesforceError(
                "token_refused", status=response.status_code, request_id=_request_id(response)
            )
        token = response.json().get("access_token")
        if not isinstance(token, str) or not token:
            raise SalesforceError("token_missing", status=200)
        return token

    def _headers(self) -> dict[str, str]:
        if self._token is None:
            self._token = self._fetch_token()
        return {"Authorization": f"Bearer {self._token}"}

    # -- calls ---------------------------------------------------------------------------------

    def _send(self, method: str, path: str, json: Any = None) -> httpx.Response:
        """One request, with one fresh token if Salesforce says the cached one expired."""
        for attempt in range(2):
            try:
                response = self._http.request(method, path, json=json, headers=self._headers())
            except httpx.HTTPError:
                raise SalesforceUnavailable("unreachable") from None
            self.last_request_id = _request_id(response)
            if response.status_code == 401 and attempt == 0:
                self._token = None  # expired or revoked: one new token, then give up
                continue
            return response
        return response

    def _fail(self, response: httpx.Response, code: str) -> SalesforceError:
        status, request_id = response.status_code, _request_id(response)
        if status >= 500 or status == 429:
            return SalesforceUnavailable(code, status=status, request_id=request_id)
        return SalesforceError(code, status=status, request_id=request_id)

    def _read(self, path: str) -> Any:
        for attempt in range(READ_ATTEMPTS):
            try:
                response = self._send("GET", path)
            except SalesforceUnavailable:
                if attempt == READ_ATTEMPTS - 1:
                    raise
                self._sleep(0.5 * 2**attempt)
                continue
            if response.status_code == 200:
                return response.json()
            error = self._fail(response, "read_failed")
            if not isinstance(error, SalesforceUnavailable) or attempt == READ_ATTEMPTS - 1:
                raise error
            self._sleep(0.5 * 2**attempt)
        raise SalesforceUnavailable("read_failed")  # pragma: no cover - the loop returns or raises

    def query(self, soql: str) -> list[dict[str, Any]]:
        """Every record a SOQL query returns, following `nextRecordsUrl`."""
        data = self._read(f"/services/data/{self.config.api_version}/query?q={quote(soql)}")
        records = list(data.get("records", []))
        while not data.get("done", True) and data.get("nextRecordsUrl"):
            data = self._read(str(data["nextRecordsUrl"]))
            records += data.get("records", [])
        return [{k: v for k, v in r.items() if k != "attributes"} for r in records]

    def download(self, path: str, *, max_bytes: int) -> bytes | None:
        """A file's bytes, streamed and stopped past `max_bytes`, whatever size the org reported:
        returns None when it's over. Retried like a read; a refusal raises SalesforceError."""
        for attempt in range(READ_ATTEMPTS):
            try:
                return self._download_once(path, max_bytes)
            except SalesforceUnavailable:
                if attempt == READ_ATTEMPTS - 1:
                    raise
                self._sleep(0.5 * 2**attempt)
        raise SalesforceUnavailable("download_failed")  # pragma: no cover - returns or raises

    def _download_once(self, path: str, max_bytes: int) -> bytes | None:
        for attempt in range(2):
            try:
                with self._http.stream("GET", path, headers=self._headers()) as response:
                    self.last_request_id = _request_id(response)
                    if response.status_code == 401 and attempt == 0:
                        self._token = None  # one new token, as for any call
                        continue
                    if response.status_code != 200:
                        raise self._fail(response, "download_failed")
                    chunks, total = [], 0
                    for chunk in response.iter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            return None  # closed here: the rest is never read
                        chunks.append(chunk)
                    return b"".join(chunks)
            except httpx.HTTPError:
                raise SalesforceUnavailable("unreachable") from None
        raise SalesforceError("download_failed", status=401)

    def get_apex(self, path: str) -> Any:
        """A read from one of GAWE's Apex endpoints, retried like any read."""
        return self._read(f"/services/apexrest/{path.lstrip('/')}")

    def post_apex(self, path: str, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        """A write to GAWE's Apex endpoint, never retried. Returns the status and the reply."""
        response = self._send("POST", f"/services/apexrest/{path.lstrip('/')}", json=dict(body))
        if response.status_code >= 500 or response.status_code == 429:
            raise self._fail(response, "write_unavailable")
        try:
            reply = response.json()
        except ValueError:
            raise SalesforceError(
                "write_reply_unreadable",
                status=response.status_code,
                request_id=_request_id(response),
            ) from None
        if not isinstance(reply, dict):
            raise SalesforceError("write_reply_unreadable", status=response.status_code)
        return response.status_code, reply

    def close(self) -> None:
        self._http.close()
