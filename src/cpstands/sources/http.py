"""The small HTTP port the source clients use, and its aiohttp implementation.

* redirects are never followed;
* the timeout limits each connect and each read, not the whole transfer;
* a compressed body is decompressed here, in bounded chunks, so the caller can report wire and
  decoded sizes and stop a decompression bomb at its size limit;
* failures are raised as :class:`TimeoutException` or :class:`TransportError` without the
  library's message, which can contain the request URL (and with it an API key).
"""

from __future__ import annotations

import zlib
from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Protocol

import aiohttp
from yarl import URL

CHUNK = 64 * 1024


class HttpError(Exception):
    """Any failure to get an answer."""


class TransportError(HttpError):
    """The connection failed or the answer was broken."""


class TimeoutException(TransportError):  # noqa: N818 - reads as "a timeout", used in except clauses
    """A connect or read took longer than allowed."""


class StreamedResponse(Protocol):
    @property
    def status_code(self) -> int: ...
    @property
    def headers(self) -> Mapping[str, str]: ...
    @property
    def num_bytes_downloaded(self) -> int: ...
    def aiter_bytes(self) -> AsyncIterator[bytes]: ...


@dataclass(frozen=True, slots=True)
class BufferedResponse:
    status_code: int
    content: bytes


class HttpPort(Protocol):
    def stream(
        self, method: str, url: str, *, params: Mapping[str, str]
    ) -> AbstractAsyncContextManager[StreamedResponse]: ...
    async def get(self, url: str, *, params: Mapping[str, str]) -> BufferedResponse: ...
    async def aclose(self) -> None: ...


def _wrap(exc: BaseException) -> TransportError:
    if isinstance(exc, TimeoutError):
        return TimeoutException(type(exc).__name__)
    return TransportError(type(exc).__name__)


_FAILURES = (aiohttp.ClientError, TimeoutError, OSError, ValueError, zlib.error)


class _Streamed:
    def __init__(self, response: aiohttp.ClientResponse) -> None:
        self._response = response
        self.status_code = response.status
        self.headers: Mapping[str, str] = response.headers
        self.num_bytes_downloaded = 0

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        encoding = self._response.headers.get("Content-Encoding", "").strip().lower()
        # wbits 47: gzip or zlib header, detected automatically
        inflater = zlib.decompressobj(47) if encoding in ("gzip", "deflate") else None
        try:
            async for chunk in self._response.content.iter_chunked(CHUNK):
                self.num_bytes_downloaded += len(chunk)
                if inflater is None:
                    yield chunk
                    continue
                data = inflater.decompress(chunk, CHUNK)
                while data:
                    yield data
                    data = inflater.decompress(inflater.unconsumed_tail, CHUNK)
            if inflater is not None:
                if tail := inflater.flush():
                    yield tail
                if self.num_bytes_downloaded and not inflater.eof:
                    raise TransportError("truncated compressed body")
        except _FAILURES as exc:
            raise _wrap(exc) from None


class AiohttpClient:
    """The session is created on first use, so the object can be built outside an event loop."""

    def __init__(self, *, timeout_s: float, headers: Mapping[str, str]) -> None:
        self.headers = {"Accept-Encoding": "gzip, deflate", **headers}
        self._timeout_s = timeout_s
        self._session: aiohttp.ClientSession | None = None

    def _open(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers=self.headers,
                timeout=aiohttp.ClientTimeout(
                    total=None, connect=self._timeout_s, sock_read=self._timeout_s
                ),
                auto_decompress=False,
                cookie_jar=aiohttp.CookieJar(),
                trust_env=True,
            )
        return self._session

    @asynccontextmanager
    async def stream(
        self, method: str, url: str, *, params: Mapping[str, str]
    ) -> AsyncIterator[StreamedResponse]:
        try:
            # ``encoded=True``: callers percent-encode path segments themselves; without it
            # yarl would turn ``%40`` or ``%2B`` back into ``@`` and ``+``
            response = await self._open().request(
                method, URL(url, encoded=True), params=dict(params), allow_redirects=False
            )
        except _FAILURES as exc:
            raise _wrap(exc) from None
        try:
            yield _Streamed(response)
        finally:
            response.release()

    async def get(self, url: str, *, params: Mapping[str, str]) -> BufferedResponse:
        async with self.stream("GET", url, params=params) as response:
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
            return BufferedResponse(response.status_code, bytes(body))

    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.close()
