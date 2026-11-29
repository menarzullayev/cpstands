from __future__ import annotations

import json
import random
from datetime import UTC, datetime

import pytest

from cpstands.domain.contest import ContestPhase
from cpstands.sources.base import PermanentSourceError, SourcePort
from cpstands.sources.codeforces import ClientConfig, CodeforcesClient, CodeforcesSource
from tests.support import fake_http
from tests.support.clock import FakeClock
from tests.support.fake_http import FakeHttp
from tests.support.synth import load_fixture

KNOWN = {"tourist": "tourist", "jiangly": "jiangly", "benq": "Benq", "um_nik": "Um_nik"}


def make_source(
    handler: object = None,
) -> tuple[CodeforcesSource, list[fake_http.Request]]:
    seen: list[fake_http.Request] = []

    def respond(request: fake_http.Request) -> fake_http.Response:
        seen.append(request)
        path = request.path
        if path.endswith("contest.list"):
            return fake_http.Response(200, content=load_fixture("contest_list.json"))
        if path.endswith("contest.standings"):
            return fake_http.Response(200, content=load_fixture("standings_small.json"))
        if path.endswith("user.info"):
            requested = request.params["handles"].split(";")
            for handle in requested:
                if handle.lower() not in KNOWN:
                    body = {
                        "status": "FAILED",
                        "comment": f"handles: User with handle {handle} not found",
                    }
                    return fake_http.Response(400, content=json.dumps(body).encode())
            result = [{"handle": KNOWN[h.lower()]} for h in requested]
            return fake_http.Response(
                200, content=json.dumps({"status": "OK", "result": result}).encode()
            )
        if path.endswith("user.rating"):
            row = {
                "contestId": 7, "contestName": "Round", "rank": 3, "oldRating": 1500,
                "newRating": 1530, "ratingUpdateTimeSeconds": 1_700_000_000,
            }  # fmt: skip
            return fake_http.Response(
                200, content=json.dumps({"status": "OK", "result": [row]}).encode()
            )
        if path.endswith("contest.ratingChanges"):
            if request.params["contestId"] == "8":
                body = {"status": "FAILED", "comment": "contestId: Rating changes are unavailable"}
                return fake_http.Response(400, content=json.dumps(body).encode())
            row = {"handle": "tourist", "rank": 1, "oldRating": 3800, "newRating": 3850}
            return fake_http.Response(
                200, content=json.dumps({"status": "OK", "result": [row]}).encode()
            )
        if path.endswith("user.status"):
            row = {
                "id": 11, "contestId": 7, "creationTimeSeconds": 1_700_000_100, "verdict": "OK",
                "problem": {"index": "B", "name": "Bees"}, "author": {"participantType": "PRACTICE"},
            }  # fmt: skip
            return fake_http.Response(
                200, content=json.dumps({"status": "OK", "result": [row]}).encode()
            )
        return fake_http.Response(404)

    http = FakeHttp(respond)
    client = CodeforcesClient(
        ClientConfig(),
        http=http,
        clock=FakeClock(),
        rng=random.Random(2),
        now=lambda: datetime(2026, 11, 8, tzinfo=UTC),
    )
    return CodeforcesSource(client), seen


def test_source_satisfies_the_port() -> None:
    source, _ = make_source()
    assert isinstance(source, SourcePort)
    assert source.platform == "codeforces"


async def test_list_contests() -> None:
    source, _ = make_source()
    result = await source.list_contests()
    assert len(result.contests) == 12
    assert result.skipped == 0
    assert any(c.phase is ContestPhase.BEFORE for c in result.contests)
    assert result.meta.decoded_bytes > 0


async def test_fetch_standings_filters_to_watched_handles() -> None:
    source, seen = make_source()
    fetch = await source.fetch_standings(2249, frozenset({"user_00001", "user_00002"}))
    assert {r.key for r in fetch.snapshot.results} == {"user_00001", "user_00002"}
    assert fetch.snapshot.rows_scanned == 120
    assert seen[0].url.params["contestId"] == "2249"
    assert "handles" not in seen[0].url.params  # server-side filtering is forbidden (EVID-002)
    assert set(seen[0].url.params.keys()) == {"contestId"}


async def test_resolve_handles_all_known_returns_canonical_spelling() -> None:
    source, seen = make_source()
    result = await source.resolve_handles(["BENQ", "Tourist"])
    assert result.known == {"benq": "Benq", "tourist": "tourist"}
    assert result.unknown == ()
    assert len(seen) == 1


async def test_resolve_handles_reports_unknown_and_keeps_the_valid_ones() -> None:
    source, seen = make_source()
    result = await source.resolve_handles(
        ["tourist", "no_such_user_zzq", "jiangly", "also_missing"]
    )
    assert set(result.known) == {"tourist", "jiangly"}
    assert set(result.unknown) == {"no_such_user_zzq", "also_missing"}
    assert len(seen) == 3  # each unknown handle costs one extra request


async def test_invalid_handle_format_never_reaches_the_network() -> None:
    source, seen = make_source()
    result = await source.resolve_handles(["bad handle!", "x" * 40, "", "tourist"])
    assert set(result.known) == {"tourist"}
    assert set(result.unknown) == {"bad handle!", "x" * 40, ""}
    assert len(seen) == 1
    assert "bad handle" not in str(seen[0].url)


async def test_duplicate_handles_are_sent_once() -> None:
    source, seen = make_source()
    result = await source.resolve_handles(["tourist", "TOURIST", "Tourist"])
    assert set(result.known) == {"tourist"}
    assert seen[0].url.params["handles"] == "tourist"


async def test_large_input_is_split_into_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cpstands.sources.codeforces.source.USER_INFO_BATCH", 2)
    source, seen = make_source()
    result = await source.resolve_handles(["tourist", "jiangly", "benq", "um_nik", "tourist"])
    assert set(result.known) == {"tourist", "jiangly", "benq", "um_nik"}
    assert [r.url.params["handles"] for r in seen] == ["tourist;jiangly", "benq;um_nik"]


async def test_rating_history_asks_for_one_handle_only() -> None:
    source, seen = make_source()
    history = await source.fetch_rating_history("tourist")
    assert [(c.contest_id, c.delta) for c in history] == [(7, 30)]
    assert dict(seen[0].url.params) == {"handle": "tourist"}


async def test_contest_rating_changes_and_an_unavailable_contest() -> None:
    source, seen = make_source()
    (change,) = await source.fetch_contest_rating_changes(7)
    assert (change.handle, change.delta) == ("tourist", 50)
    assert dict(seen[0].url.params) == {"contestId": "7"}
    with pytest.raises(PermanentSourceError):
        await source.fetch_contest_rating_changes(8)


async def test_user_submissions_ask_for_a_bounded_page() -> None:
    source, seen = make_source()
    (submission,) = await source.fetch_user_submissions("tourist", count=30)
    assert (submission.contest_id, submission.problem_index, submission.accepted) == (7, "B", True)
    assert dict(seen[0].url.params) == {"handle": "tourist", "from": "1", "count": "30"}
