"""An in-memory stand-in for :class:`cpstands.sources.http.HttpPort`: no sockets, no network.

Real transport behaviour (compression, timeouts, redirects, broken connections) is covered by
``tests/test_http_transport.py`` against a local server.
"""

from __future__ import annotations

import json as jsonlib
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlencode, urlsplit

from multidict import CIMultiDict

from cpstands.sources.http import BufferedResponse


class Url(str):
    """The full URL as text, with the parts the tests look at."""

    path: str
    params: dict[str, str]

    def __new__(cls, base: str, params: Mapping[str, str]) -> Url:
        url = super().__new__(cls, f"{base}?{urlencode(params)}" if params else base)
        url.path = urlsplit(base).path
        url.params = dict(params)
        return url


class Request:
    def __init__(self, method: str, url: str, params: Mapping[str, str]) -> None:
        self.method = method
        self.url = Url(url, params)
        self.path = self.url.path
        self.params = self.url.params


class Response:
    def __init__(
        self,
        status_code: int,
        *,
        content: bytes = b"",
        headers: Mapping[str, str] | None = None,
        json: Any = None,
    ) -> None:
        self.status_code = status_code
        self.content = content if json is None else jsonlib.dumps(json).encode()
        self.headers: CIMultiDict[str] = CIMultiDict(headers or {})
        self.num_bytes_downloaded = len(self.content)

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self.content), 1024):
            yield self.content[start : start + 1024]


Handler = Callable[[Request], Response]


class FakeHttp:
    def __init__(self, handler: Handler) -> None:
        self._handler = handler

    @asynccontextmanager
    async def stream(
        self, method: str, url: str, *, params: Mapping[str, str]
    ) -> AsyncIterator[Response]:
        yield self._handler(Request(method, url, params))

    async def get(self, url: str, *, params: Mapping[str, str]) -> BufferedResponse:
        response = self._handler(Request("GET", url, params))
        return BufferedResponse(response.status_code, response.content)

    async def aclose(self) -> None:
        return None
