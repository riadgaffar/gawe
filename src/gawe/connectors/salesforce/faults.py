"""Failures between GAWE and a real Salesforce org, for the live tests and probes (M31 S3, D8).

`FaultTransport` wraps a real httpx transport. For the next rating write it can:
- send the request, let Salesforce apply it, then throw the reply away and raise a timeout, as if
  the network dropped it (`drop_reply_after_write`);
- time out before sending anything (`timeout_before_write`).

Reads always pass through. Each switch fires once and turns itself off.
"""

import httpx

from gawe.connectors.salesforce.connector import RATING_ENDPOINT


class FaultTransport(httpx.BaseTransport):
    def __init__(self, inner: httpx.BaseTransport | None = None) -> None:
        self._inner = inner or httpx.HTTPTransport()
        self.drop_reply_after_write = False
        self.timeout_before_write = False
        self.writes_sent = 0

    def _is_write(self, request: httpx.Request) -> bool:
        return (
            request.method == "POST" and request.url.path == f"/services/apexrest/{RATING_ENDPOINT}"
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if not self._is_write(request):
            return self._inner.handle_request(request)
        if self.timeout_before_write:
            self.timeout_before_write = False
            raise httpx.ConnectTimeout("timed out before the write was sent", request=request)
        response = self._inner.handle_request(request)
        self.writes_sent += 1
        if self.drop_reply_after_write:
            self.drop_reply_after_write = False
            response.read()
            response.close()
            raise httpx.ReadTimeout(
                "the reply was lost after Salesforce received the write", request=request
            )
        return response

    def close(self) -> None:
        self._inner.close()
