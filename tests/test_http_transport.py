"""Transport behaviour of the source clients against a real local HTTP server.

Independent of the HTTP library: the clients build their own transport here (``http`` is not
injected), so the same file runs before and after the library is replaced.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import random
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from cpstands.sources.base import (
    PermanentSourceError,
    ResponseTooLargeError,
    RetryableSourceError,
)
from cpstands.sources.codeforces import friends as cf_friends
from cpstands.sources.codeforces.client import ClientConfig, CodeforcesClient
from cpstands.sources.kep.client import KepClient, KepClientConfig
from tests.support.clock import FakeClock

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
OK = json.dumps({"status": "OK", "result": ["y" * 20] * 2000}).encode()


class Server:
    def __init__(self) -> None:
        self.seen: list[web.Request] = []
        self.handler: Handler
        self.url = ""


@pytest.fixture
async def server() -> AsyncIterator[Server]:
    state = Server()

    async def dispatch(request: web.Request) -> web.StreamResponse:
        state.seen.append(request)
        return await state.handler(request)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", dispatch)
    test_server = TestServer(app)
    await test_server.start_server()
    state.url = str(test_server.make_url("/api"))
    yield state
    await test_server.close()


def reply(status: int = 200, body: bytes = OK, headers: dict[str, str] | None = None) -> Handler:
    async def handler(_request: web.Request) -> web.StreamResponse:
        return web.Response(status=status, body=body, headers=headers)

    return handler


@pytest.fixture
async def clients(server: Server) -> AsyncIterator[Callable[..., Any]]:
    made: list[Any] = []

    def make(kind: str = "cf", **config: Any) -> Any:
        config = {"base_url": server.url, "max_retries": 0, "breaker_threshold": 99, **config}
        common = {
            "clock": FakeClock(),
            "rng": random.Random(1),
            "now": lambda: datetime(2026, 11, 8, tzinfo=UTC),
        }
        client: Any = (
            CodeforcesClient(ClientConfig(**config), **common)  # type: ignore[arg-type]
            if kind == "cf"
            else KepClient(KepClientConfig(**config), **common)  # type: ignore[arg-type]
        )
        made.append(client)
        return client

    yield make
    for client in made:
        await client.aclose()


def fetch(client: Any, kind: str, params: dict[str, str] | None = None) -> Any:
    return client.fetch("contest.list" if kind == "cf" else "contests/502/", params)


KINDS = ["cf", "kep"]


@pytest.mark.parametrize("kind", KINDS)
async def test_request_line_headers_and_meta(server: Server, clients: Any, kind: str) -> None:
    server.handler = reply(
        headers={"Expires": "Sat, 08 Nov 2026 12:01:00 GMT", "X-Proxy-Cache": "HIT"}
    )
    raw = await fetch(clients(kind), kind, {"gym": "false", "q": "a b;c"})
    (request,) = server.seen
    assert request.method == "GET"
    assert request.path == ("/api/contest.list" if kind == "cf" else "/api/contests/502/")
    assert dict(request.query) == {"gym": "false", "q": "a b;c"}
    assert "cpstands" in request.headers["User-Agent"]
    assert "gzip" in request.headers["Accept-Encoding"]
    assert (raw.status_code, raw.body) == (200, OK)
    assert raw.meta.wire_bytes == raw.meta.decoded_bytes == len(OK)
    assert raw.meta.cache_status == "HIT"
    assert raw.meta.expires_at == datetime(2026, 11, 8, 12, 1, tzinfo=UTC)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    ("encoding", "compress"), [("gzip", gzip.compress), ("deflate", zlib.compress)]
)
async def test_compressed_body_reports_both_sizes(
    server: Server, clients: Any, kind: str, encoding: str, compress: Callable[[bytes], bytes]
) -> None:
    packed = compress(OK)
    server.handler = reply(body=packed, headers={"Content-Encoding": encoding})
    raw = await fetch(clients(kind), kind)
    assert raw.body == OK
    assert (raw.meta.wire_bytes, raw.meta.decoded_bytes) == (len(packed), len(OK))


@pytest.mark.parametrize("kind", KINDS)
async def test_compressed_bomb_is_stopped_by_the_decoded_limit(
    server: Server, clients: Any, kind: str
) -> None:
    packed = gzip.compress(b"0" * 20_000_000)
    assert len(packed) < 100_000
    server.handler = reply(body=packed, headers={"Content-Encoding": "gzip"})
    with pytest.raises(ResponseTooLargeError):
        await fetch(clients(kind, max_body_bytes=100_000), kind)


@pytest.mark.parametrize("kind", KINDS)
async def test_declared_and_chunked_oversize_are_refused(
    server: Server, clients: Any, kind: str
) -> None:
    server.handler = reply(body=b"x" * 5000)
    with pytest.raises(ResponseTooLargeError, match="declared"):
        await fetch(clients(kind, max_body_bytes=1024), kind)

    async def chunked(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        response.enable_chunked_encoding()
        await response.prepare(request)
        for _ in range(5):
            await response.write(b"x" * 1000)
        await response.write_eof()
        return response

    server.handler = chunked
    with pytest.raises(ResponseTooLargeError, match="streaming"):
        await fetch(clients(kind, max_body_bytes=1024), kind)


@pytest.mark.parametrize("kind", KINDS)
async def test_redirect_is_not_followed(server: Server, clients: Any, kind: str) -> None:
    server.handler = reply(302, b"", {"Location": "/api/elsewhere"})
    with pytest.raises(PermanentSourceError, match="302"):
        await fetch(clients(kind), kind)
    assert len(server.seen) == 1


@pytest.mark.parametrize("kind", KINDS)
async def test_server_errors_and_retry_after(server: Server, clients: Any, kind: str) -> None:
    server.handler = reply(429, b"", {"Retry-After": "7"})
    with pytest.raises(RetryableSourceError) as info:
        await fetch(clients(kind), kind)
    assert info.value.retry_after_s == 7.0


@pytest.mark.parametrize("kind", KINDS)
async def test_read_timeout_is_retried(server: Server, clients: Any, kind: str) -> None:
    async def slow_once(_request: web.Request) -> web.StreamResponse:
        if len(server.seen) == 1:
            await asyncio.sleep(1.0)
        return web.Response(body=OK)

    server.handler = slow_once
    raw = await fetch(clients(kind, timeout_s=0.25, max_retries=1), kind)
    assert raw.body == OK
    assert len(server.seen) == 2


@pytest.mark.parametrize("kind", KINDS)
async def test_timeout_message(server: Server, clients: Any, kind: str) -> None:
    async def slow(_request: web.Request) -> web.StreamResponse:
        await asyncio.sleep(1.0)
        return web.Response(body=OK)

    server.handler = slow
    with pytest.raises(RetryableSourceError, match="timeout calling"):
        await fetch(clients(kind, timeout_s=0.2), kind)


@pytest.mark.parametrize("kind", KINDS)
async def test_dropped_and_truncated_connections_are_retryable(
    server: Server, clients: Any, kind: str
) -> None:
    async def drop(request: web.Request) -> web.StreamResponse:
        assert request.transport is not None
        request.transport.close()
        return web.Response()

    server.handler = drop
    with pytest.raises(RetryableSourceError, match="transport error"):
        await fetch(clients(kind), kind)

    async def truncated(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Length": "5000"})
        await response.prepare(request)
        await response.write(b"x" * 100)
        assert request.transport is not None
        request.transport.close()
        return response

    server.handler = truncated
    with pytest.raises(RetryableSourceError):
        await fetch(clients(kind), kind)


@pytest.mark.parametrize("kind", KINDS)
async def test_connection_refused_is_retryable(clients: Any, kind: str) -> None:
    with pytest.raises(RetryableSourceError, match="transport error"):
        await fetch(clients(kind, base_url="http://127.0.0.1:9/api"), kind)


async def test_codeforces_400_and_kep_404_are_returned(server: Server, clients: Any) -> None:
    server.handler = reply(400, b'{"status": "FAILED"}')
    assert (await fetch(clients("cf"), "cf")).status_code == 400
    server.handler = reply(404, b"{}")
    assert (await fetch(clients("kep"), "kep")).status_code == 404


async def test_friends_call_over_real_http(server: Server) -> None:
    server.handler = reply(body=b'{"status": "OK", "result": ["tourist"]}')
    got = await cf_friends.fetch_friends(
        "KEY-1", "SECRET-1", base_url=server.url, now=lambda: 1_700_000_000.0, rand=lambda: "abcdef"
    )
    assert got == ("tourist",)
    (request,) = server.seen
    assert request.path == "/api/user.friends"
    assert set(request.query) == {"apiKey", "time", "apiSig"}
    assert "SECRET-1" not in request.path_qs
    assert "cpstands" in request.headers["User-Agent"]


@pytest.mark.parametrize("base", ["http://127.0.0.1:9/api", "http://", "nonsense"])
async def test_friends_unreachable_never_leaks_the_key(base: str) -> None:
    with pytest.raises(RetryableSourceError) as info:
        await cf_friends.fetch_friends("KEY-1", "SECRET-1", base_url=base)
    assert "KEY-1" not in str(info.value)
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__


async def test_friends_redirect_is_not_followed(server: Server) -> None:
    server.handler = reply(302, b'{"status": "OK", "result": []}', {"Location": "/api/other"})
    # the signed URL must never be sent anywhere else; the body of the 3xx answer itself is read
    assert await cf_friends.fetch_friends("KEY-1", "SECRET-1", base_url=server.url) == ()
    assert len(server.seen) == 1


async def test_an_encoded_path_reaches_the_server_unchanged(server: Server, clients: Any) -> None:
    server.handler = reply()
    await clients("kep").fetch("contests-rating/a%2Bb%40c.d%20e/")
    (request,) = server.seen
    assert request.raw_path == "/api/contests-rating/a%2Bb%40c.d%20e/"
