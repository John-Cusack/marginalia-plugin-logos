"""What an ingest does when Logos answers 429.

The Lexham Research Lexicon took five runs to reach rho, each cut off by a rate
limit, and each resume silently skipped one entry: the checkpoint recorded the
article that *failed*, and resuming starts after whatever the checkpoint names.
These drive the same walk over the same fakes as the resumable-ingest suite,
with a Logos that refuses requests.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from logos.http import client as client_module
from logos.http.client import LogosClient, LogosRateLimited
from logos.ingest import pacing
from logos.ingest.pacing import PacedFetcher
from logos.tools import ingest_book
from tests.fake_logos import ORDER, RESOURCE, FakeLogos
from tests.unit.ingestion_double import RecordingIngestionClient
from tests.unit.test_resumable_ingest_sdk import StagingTables

pytestmark = pytest.mark.unit


def _limited(retry_after: str | None = None) -> LogosRateLimited:
    request = httpx.Request("GET", "https://app.logos.com/api")
    headers = {"retry-after": retry_after} if retry_after is not None else {}
    return LogosRateLimited(
        "429", request=request, response=httpx.Response(429, headers=headers, request=request),
    )


class LimitedLogos(FakeLogos):
    """Refuses one article, or everything, and records each refusal."""

    def __init__(self) -> None:
        super().__init__()
        self.refuse_article: str | None = None
        self.refuse_all = False
        self.toc: dict | None = None
        self.refused: list[str] = []

    async def get(self, path: str) -> dict:
        article = path.rsplit("/", 1)[1] if "/articles/" in path else None
        if self.refuse_all or (article and article == self.refuse_article):
            self.refused.append(path)
            raise _limited()
        if self.toc is not None and path.endswith("/tableofcontents"):
            return self.toc
        return await super().get(path)


@pytest.fixture
def naps(monkeypatch):
    """Every wait the run asks for, taken without waiting."""
    taken: list[float] = []

    async def nap(seconds):
        taken.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", nap)
    return taken


@pytest.fixture
def world(naps):
    api, tables = LimitedLogos(), StagingTables()
    with ExitStack() as stack:
        stack.enter_context(patch.object(ingest_book, "logos_client", api))
        for name in (
            "get_ingest_progress", "upsert_ingest_progress", "save_article_text",
            "insert_chunks", "get_max_batch_summary", "get_all_pending_chunks",
            "get_ordered_article_texts", "get_article_texts",
            "mark_resource_chunks_stored",
        ):
            stack.enter_context(patch.object(ingest_book, name, getattr(tables, name)))
        yield api, tables


def _staged(tables: StagingTables) -> list[str]:
    return list(dict.fromkeys(c["article_id"] for c in tables.chunks))


# ── The client ───────────────────────────────────────────────────────────────


@pytest.fixture
def answering(monkeypatch):
    """A real LogosClient over a canned response."""
    monkeypatch.setattr(client_module, "ensure_session_keeper", lambda: None)
    monkeypatch.setattr(client_module, "get_cookie_header", lambda: "auth2=x")

    def build(status: int, headers: dict[str, str] | None = None) -> LogosClient:
        logos = LogosClient()
        logos._client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(status, headers=headers or {}, json={})
        ))
        return logos

    return build


async def test_a_429_is_its_own_error_and_still_an_http_error(answering) -> None:
    with pytest.raises(LogosRateLimited) as caught:
        await answering(429, {"Retry-After": "90"}).get("/api/app/me")
    assert caught.value.retry_after == 90
    assert isinstance(caught.value, httpx.HTTPStatusError)
    assert caught.value.response.status_code == 429


async def test_other_failures_are_not_mistaken_for_a_limit(answering) -> None:
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await answering(503).get("/api/app/me")
    assert not isinstance(caught.value, LogosRateLimited)


def test_retry_after_may_be_a_date_or_missing_or_nonsense() -> None:
    later = format_datetime(datetime.now(UTC) + timedelta(seconds=120), usegmt=True)
    assert _limited(later).retry_after == pytest.approx(120, abs=3)
    past = format_datetime(datetime.now(UTC) - timedelta(hours=1), usegmt=True)
    assert _limited(past).retry_after == 0
    assert _limited().retry_after is None
    assert _limited("soon").retry_after is None


# ── Pacing ───────────────────────────────────────────────────────────────────


def _fetcher(outcomes: list, **kwargs) -> tuple[PacedFetcher, list[float]]:
    naps: list[float] = []

    async def nap(seconds):
        naps.append(seconds)

    get = AsyncMock(side_effect=outcomes)
    return PacedFetcher(get, sleep=nap, **kwargs), naps


async def test_nothing_is_slowed_until_logos_objects() -> None:
    fetcher, naps = _fetcher([{"n": 1}, {"n": 2}])
    assert [await fetcher.get("/a"), await fetcher.get("/b")] == [{"n": 1}, {"n": 2}]
    assert naps == []


async def test_it_waits_as_long_as_it_is_told_then_keeps_a_gap() -> None:
    fetcher, naps = _fetcher([_limited("45"), {"n": 1}, {"n": 2}])
    assert await fetcher.get("/a") == {"n": 1}
    assert await fetcher.get("/b") == {"n": 2}
    assert naps == [45, 0.5, 0.5], "the wait asked for, then a gap before each request"


async def test_waits_grow_when_logos_gives_no_time() -> None:
    fetcher, naps = _fetcher([_limited(), _limited(), {"n": 1}], waits=(10, 20))
    assert await fetcher.get("/a") == {"n": 1}
    assert [n for n in naps if n >= 10] == [10, 20]


async def test_it_gives_up_once_the_waits_are_used() -> None:
    fetcher, _ = _fetcher([_limited()] * 3, waits=(10, 20))
    with pytest.raises(LogosRateLimited):
        await fetcher.get("/a")
    assert fetcher.waited == 30


async def test_a_wait_past_the_budget_is_not_started() -> None:
    fetcher, naps = _fetcher([_limited("3600")], budget=600)
    with pytest.raises(LogosRateLimited):
        await fetcher.get("/a")
    assert naps == [], "an hour's wait is the caller's to schedule, not the run's to sit in"


# ── The walk ─────────────────────────────────────────────────────────────────


async def test_a_limited_walk_stops_and_the_next_run_loses_nothing(world) -> None:
    """The defect: A.2.1 was recorded as read, so the resume began at B.1."""
    api, tables = world
    ingestion = RecordingIngestionClient()
    api.refuse_article = "A.2.1"

    first = await ingest_book.handler(resource_id=RESOURCE, ingestion=ingestion)

    assert first["walk_status"] == "rate_limited"
    assert "next_step" in first
    assert first["last_article_read"] == "A.2"
    assert first["failed_articles"] == [], "it was refused, not missing"
    assert tables.progress["last_article_id"] == "A.2"
    assert tables.progress["walk_complete"] is False
    assert first["store_status"] == "complete", "what was read is searchable now"

    api.refuse_article = None
    second = await ingest_book.handler(resource_id=RESOURCE, ingestion=ingestion)

    assert second["walk_status"] == "complete"
    assert _staged(tables) == ORDER, "every article, once, in book order"


async def test_a_limit_never_triggers_the_search_for_neighbouring_articles(world) -> None:
    api, _ = world
    api.refuse_article = "B.1"

    await ingest_book.handler(resource_id=RESOURCE, ingestion=None)

    assert {p.rsplit("/", 1)[1] for p in api.refused} == {"B.1"}
    assert len(api.refused) == len(pacing.RATE_LIMIT_WAITS) + 1
    assert "B.2" not in api.fetched, "the walk did not jump past the refused article"


async def test_a_limit_that_lifts_mid_run_is_waited_out(world, naps) -> None:
    api, tables = world
    api.refuse_article = "A.2.1"
    get = api.get

    async def lifts_after_two(path):
        try:
            return await get(path)
        finally:
            if len(api.refused) == 2:
                api.refuse_article = None

    with patch.object(api, "get", lifts_after_two):
        result = await ingest_book.handler(resource_id=RESOURCE, ingestion=None)

    assert result["walk_status"] == "complete"
    assert _staged(tables) == ORDER
    assert result["timing"]["rate_limit_wait_seconds"] == 90
    assert naps[:1] == [30]


async def test_a_resume_refused_at_once_does_not_mark_the_book_finished(world) -> None:
    """Failing to fetch the resume article left no next article, which the walk
    read as the end of the book: it was marked complete and never resumed."""
    api, tables = world
    api.refuse_article = "A.2.1"
    await ingest_book.handler(resource_id=RESOURCE, ingestion=None)
    before = dict(tables.progress)

    api.refuse_article = "A.2"  # the article the resume starts from
    result = await ingest_book.handler(resource_id=RESOURCE, ingestion=None)

    assert result["walk_status"] == "rate_limited"
    assert tables.progress == before, "the checkpoint is untouched"


async def test_a_resume_that_cannot_load_its_place_is_not_finished_either(world) -> None:
    api, tables = world
    api.refuse_article = "A.2.1"
    await ingest_book.handler(resource_id=RESOURCE, ingestion=None)

    real = api._article

    def broken(article_id):
        if article_id == "A.2":
            raise httpx.ConnectError("connection reset")
        return real(article_id)

    with patch.object(api, "_article", broken):
        result = await ingest_book.handler(resource_id=RESOURCE, ingestion=None)

    assert result["walk_status"] == "partial"
    assert tables.progress["walk_complete"] is False
    assert tables.progress["last_article_id"] == "A.2"


async def test_a_refusal_before_anything_is_read_is_reported_not_raised(world) -> None:
    api, tables = world
    api.refuse_all = True

    result = await ingest_book.handler(
        resource_id=RESOURCE, ingestion=RecordingIngestionClient(),
    )

    assert result["walk_status"] == "rate_limited"
    assert result["store_status"] == "not_attempted"
    assert tables.progress is None, "the next run starts the book from the top"


async def test_a_checkpoint_left_by_an_older_release_is_read_not_skipped(world) -> None:
    """Books interrupted under 0.2.1 name an article nothing was stored for."""
    api, tables = world
    api.refuse_article = "A.2.1"
    await ingest_book.handler(resource_id=RESOURCE, ingestion=None)
    tables.progress["last_article_id"] = "A.2.1"  # what 0.2.1 wrote

    api.refuse_article = None
    result = await ingest_book.handler(resource_id=RESOURCE, ingestion=None)

    assert result["walk_status"] == "complete"
    assert _staged(tables) == ORDER


async def test_a_resumed_book_counts_what_earlier_runs_stored(world) -> None:
    """Every contents entry before the resume point used to count as missed, so
    a book finished over two runs was never reported finished."""
    api, tables = world
    nodes = [type("Node", (), {"id": a, "author": None})() for a in ORDER]
    api.toc = {"items": []}
    with (
        patch.object(ingest_book, "walk_toc", lambda _data: nodes),
        patch.object(ingest_book, "TocOffsetIndex",
                     lambda _nodes: type("Index", (), {"lookup": lambda *_a: None})()),
    ):
        api.refuse_article = "B.1"
        await ingest_book.handler(resource_id=RESOURCE, ingestion=None)
        api.refuse_article = None
        result = await ingest_book.handler(resource_id=RESOURCE, ingestion=None)

    assert result["missed_toc_articles"] == []
    assert result["walk_status"] == "complete"


async def test_a_resumed_book_stores_only_the_new_part(world) -> None:
    api, tables = world
    ingestion = RecordingIngestionClient()
    api.refuse_article = "B.1"
    await ingest_book.handler(resource_id=RESOURCE, ingestion=ingestion)
    api.refuse_article = None
    await ingest_book.handler(resource_id=RESOURCE, ingestion=ingestion)

    first, second = ingestion.calls
    assert tables.texts["A.1"] in first["full_text"]
    assert tables.texts["A.1"] not in second["full_text"], "already stored by the first run"
    held = [n.metadata["article_id"] for n in second["node_drafts"]
            if n.metadata.get("article_id")]
    assert held == ["B.1", "B.2"]


# ── Filling gaps ─────────────────────────────────────────────────────────────


async def test_named_articles_fill_a_gap_without_moving_the_walk(world) -> None:
    api, tables = world
    ingestion = RecordingIngestionClient()
    await ingest_book.handler(resource_id=RESOURCE, ingestion=ingestion)
    tables.chunks = [c for c in tables.chunks if c["article_id"] != "A.2.1"]
    del tables.texts["A.2.1"]
    before = dict(tables.progress)

    result = await ingest_book.handler(
        resource_id=RESOURCE, article_ids=["A.2.1", "A.1", "A.2.1"], ingestion=ingestion,
    )

    assert result["articles_added"] == ["A.2.1"]
    assert result["already_stored"] == ["A.1"]
    assert result["store_status"] == "complete"
    assert tables.progress == before
    assert ingestion.calls[-1]["full_text"] == tables.texts["A.2.1"]


async def test_gap_filling_reports_what_a_limit_kept_it_from(world) -> None:
    api, tables = world
    api.refuse_article = "A.2"

    result = await ingest_book.handler(
        resource_id=RESOURCE, article_ids=["A.1", "A.2", "B.1"], ingestion=None,
    )

    assert result["walk_status"] == "rate_limited"
    assert result["articles_added"] == ["A.1"]
    assert result["not_reached"] == ["A.2", "B.1"]
