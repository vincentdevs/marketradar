import asyncio
import json
from datetime import UTC, timedelta

import pytest
from pydantic import ValidationError

from marketradar.collectors import RadarError, public_addresses
from marketradar.models import (
    AccountInput,
    Profile,
    ReviewStatus,
    ScheduleInput,
    SignalInput,
    SignalType,
    SourceInput,
    utcnow,
)
from marketradar.scoring import score_signal
from marketradar.service import Radar
from marketradar.store import Store


@pytest.fixture
def radar(tmp_path):
    return Radar(Store(tmp_path / "radar.sqlite3"))


@pytest.fixture
def account(radar):
    return radar.upsert_account(AccountInput(name="Example", domain="example.com", tags=["B2B"]))


def signal(account, external_id="job-1", **overrides):
    return SignalInput(
        account_id=account.id,
        signal_type="hiring",
        title="Hiring a growth lead",
        summary="A company job listing for its growth team",
        evidence_url="https://example.com/jobs/1",
        external_id=external_id,
        provider="test",
        **overrides,
    )


def test_persistence_and_idempotent_review(radar, account):
    value, inserted = radar.ingest(signal(account))
    assert inserted
    reviewed = radar.store.review(value.id, ReviewStatus.qualified, "Relevant hiring activity", 1)
    duplicate, inserted = Radar(Store(radar.store.path)).ingest(signal(account))
    assert not inserted and duplicate.status == "qualified" and duplicate.version == reviewed.version
    assert len(radar.signals()[0]) == 1


def test_accounts_are_upserted_by_normalised_domain(radar):
    a = radar.upsert_account(AccountInput(name="Example", domain="EXAMPLE.COM."))
    b = radar.upsert_account(AccountInput(name="Changed", domain="example.com", suppressed=True))
    assert a.id == b.id and len(radar.store.accounts()) == 1 and b.suppressed


def test_score_is_explained_and_does_not_invent_recency(radar, account):
    radar.configure(Profile(include_terms=["growth"], target_tags=["b2b"]))
    value, _ = radar.ingest(signal(account))
    assert value.score == 45
    assert next(r for r in value.score_reasons if r.rule == "freshness").points == 0
    recent = value.model_copy(update={"occurred_at": utcnow() - timedelta(days=14)})
    scored = score_signal(recent, account, radar.store.profile())
    assert scored.score == 55
    assert scored.score == round(sum(r.points for r in scored.score_reasons))


def test_profile_edits_rescore_existing_records(radar, account):
    value, _ = radar.ingest(signal(account))
    radar.configure(Profile(weights={SignalType.hiring: 60}, include_terms=["growth"]))
    assert radar.signals()[0][0].score == 65
    assert value.score == 30


def test_suppression_blocks_qualification_and_ranking(radar, account):
    value, _ = radar.ingest(signal(account))
    radar.upsert_account(AccountInput(name=account.name, domain=account.domain, suppressed=True))
    assert radar.signals()[0][0].score == 0
    assert radar.ranked_accounts() == []
    with pytest.raises(RadarError, match="suppressed"):
        radar.store.review(value.id, ReviewStatus.qualified, "", 1)


def test_concurrent_review_and_transition_guards(radar, account):
    value, _ = radar.ingest(signal(account))
    with pytest.raises(RadarError) as exc:
        radar.store.review(value.id, ReviewStatus.actioned, "", 1)
    assert exc.value.code == "INVALID_TRANSITION"
    radar.store.review(value.id, ReviewStatus.qualified, "", 1)
    with pytest.raises(RadarError) as exc:
        radar.store.review(value.id, ReviewStatus.dismissed, "", 1)
    assert exc.value.code == "VERSION_CONFLICT"


def test_cursor_continues_empty_filtered_pages(radar, account):
    for i in range(5):
        radar.ingest(signal(account, str(i)))
    first, cursor = radar.signals(limit=2, min_score=100)
    assert first == [] and cursor
    values, next_cursor = radar.signals(limit=2, cursor=cursor)
    assert len(values) == 2 and next_cursor
    values, end = radar.signals(limit=2, cursor=next_cursor)
    assert len(values) == 1 and end is None
    with pytest.raises(RadarError) as exc:
        radar.signals(status="qualified", cursor=cursor)
    assert exc.value.code == "INVALID_CURSOR"


def test_atomic_source_claim_and_expired_lease(radar, account):
    source = radar.add_source(
        SourceInput(
            name="Jobs",
            kind="lever",
            account_id=account.id,
            url="https://api.lever.co/v0/postings/example?mode=json",
            signal_type="hiring",
        )
    )
    active = radar.store.claim_run(source.id)
    with pytest.raises(RadarError) as exc:
        radar.store.claim_run(source.id)
    assert exc.value.code == "SOURCE_BUSY"
    active.started_at = utcnow() - timedelta(minutes=11)
    with radar.store.connect() as db:
        db.execute("UPDATE runs SET data=? WHERE id=?", (active.model_dump_json(), active.id))
    new = radar.store.claim_run(source.id)
    assert new.id != active.id
    assert {r.status for r in radar.store.runs(source.id, 10)} == {"running", "interrupted"}


@pytest.mark.parametrize(
    "cron,zone", [("* * * * *", "Europe/Zurich"), ("bad", "UTC"), ("0 8 * * *", "No/SuchZone")]
)
def test_invalid_schedules(cron, zone):
    with pytest.raises(ValidationError):
        ScheduleInput(cron=cron, timezone=zone)


def test_cron_next_tick_is_timezone_aware():
    from datetime import datetime

    from marketradar.scheduling import next_tick

    schedule = ScheduleInput(cron="0 8 * * 1-5", timezone="Europe/Zurich")
    assert next_tick(schedule, datetime(2026, 11, 27, 8, tzinfo=UTC)) == datetime(2026, 11, 30, 7, tzinfo=UTC)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "https://user:secret@example.com",
        "https://example.com:8443/",
        "https://example.com/#fragment",
    ],
)
def test_unsafe_url_shapes(url):
    with pytest.raises(ValidationError):
        SourceInput(name="Bad", kind="rss", account_id="x", url=url)


def test_dns_pinning_rejects_mixed_public_private_answers(monkeypatch):
    monkeypatch.setattr(
        "socket.getaddrinfo",
        lambda *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 443)), (2, 1, 6, "", ("127.0.0.1", 443))],
    )
    with pytest.raises(RadarError) as exc:
        public_addresses("https://example.com")
    assert exc.value.code == "URL_BLOCKED"


def test_future_and_naive_event_dates_rejected(account):
    for date in (utcnow().replace(tzinfo=None), utcnow() + timedelta(days=1)):
        with pytest.raises(ValidationError):
            signal(account, occurred_at=date)


def test_rank_combines_events_without_unbounded_scores(radar, account):
    radar.configure(Profile(minimum_score=20))
    for i in range(10):
        radar.ingest(signal(account, str(i)))
    ranking = radar.ranked_accounts()[0]
    assert ranking.score == 45 and ranking.qualifying_signals == 10 and len(ranking.top_signals) == 3


class FakeFetcher:
    def __init__(self, body, content_type="application/json", robots="User-agent: *\nAllow: /"):
        self.body, self.content_type, self.robots = body, content_type, robots
        self.calls = []

    async def fetch(self, url, **kwargs):
        self.calls.append(url)
        return (self.robots, "text/plain") if url.endswith("robots.txt") else (self.body, self.content_type)


async def test_lever_collection_dedup_and_filtering(radar, account):
    radar.fetcher = FakeFetcher(
        json.dumps(
            [
                {
                    "id": "one",
                    "text": "Growth Lead",
                    "descriptionPlain": "Growth team",
                    "hostedUrl": "https://example.com/jobs/1",
                },
                {"id": "two", "text": "Accountant", "hostedUrl": "https://example.com/jobs/2"},
            ]
        )
    )
    source = radar.add_source(
        SourceInput(
            name="Jobs",
            kind="lever",
            account_id=account.id,
            url="https://api.lever.co/v0/postings/example?mode=json",
            signal_type="hiring",
            include_terms=["growth"],
        )
    )
    first, second = await radar.run_source(source.id), await radar.run_source(source.id)
    assert first.status == "succeeded" and first.inserted == 1 and first.filtered == 1
    assert second.duplicates == 1 and second.inserted == 0


async def test_greenhouse_does_not_use_updated_at_as_creation_date(radar, account):
    radar.fetcher = FakeFetcher(
        json.dumps(
            {
                "jobs": [
                    {
                        "id": 1,
                        "title": "Growth",
                        "updated_at": utcnow().isoformat(),
                        "absolute_url": "https://example.com/jobs/1",
                        "location": {"name": "Zurich"},
                    }
                ]
            }
        )
    )
    source = radar.add_source(
        SourceInput(
            name="Jobs",
            kind="greenhouse",
            account_id=account.id,
            url="https://boards-api.greenhouse.io/v1/boards/example/jobs",
            signal_type="hiring",
        )
    )
    assert (await radar.run_source(source.id)).inserted == 1
    assert radar.signals()[0][0].occurred_at is None


async def test_rss_validates_before_writing(radar, account):
    radar.fetcher = FakeFetcher(
        """<rss version="2.0"><channel><title>Example</title>
      <item><title>Product launch</title><link>https://example.com/news/1</link><guid>1</guid></item>
      <item><title>Broken entry</title></item></channel></rss>""",
        "application/rss+xml",
    )
    source = radar.add_source(
        SourceInput(name="News", kind="rss", account_id=account.id, url="https://example.com/feed")
    )
    run = await radar.run_source(source.id)
    assert run.status == "failed" and run.error_code == "INVALID_SOURCE_DATA"
    assert radar.signals()[0] == []


async def test_atom_feed(radar, account):
    radar.fetcher = FakeFetcher(
        """<feed xmlns="http://www.w3.org/2005/Atom"><title>Example</title>
      <entry><title>Launch</title><id>one</id><link href="https://example.com/news/1"/>
      <updated>2026-01-01T00:00:00Z</updated><summary>New release</summary></entry></feed>""",
        "application/atom+xml",
    )
    source = radar.add_source(
        SourceInput(name="News", kind="rss", account_id=account.id, url="https://example.com/feed")
    )
    assert (await radar.run_source(source.id)).inserted == 1


def webpage(radar, account):
    return radar.add_source(
        SourceInput(
            name="Pricing",
            kind="webpage",
            account_id=account.id,
            url="https://example.com/pricing",
            selector="main",
            signal_type="website_change",
            terms_url="https://example.com/terms",
            terms_reviewed_at=utcnow(),
            automation_allowed=True,
        )
    )


async def test_webpage_baseline_change_and_selector_recovery(radar, account):
    fetcher = radar.fetcher = FakeFetcher("<main>Price CHF 20</main>", "text/html")
    source = webpage(radar, account)
    assert (await radar.run_source(source.id)).inserted == 0
    fetcher.body = "<main>Price CHF 30</main>"
    assert (await radar.run_source(source.id)).inserted == 1
    assert (await radar.run_source(source.id)).duplicates == 0
    fetcher.body = "<article>Redesigned page</article>"
    assert (await radar.run_source(source.id)).error_code == "SELECTOR_EMPTY"
    assert radar.store.snapshot(source.id) == "Price CHF 30"


async def test_robots_denial_prevents_page_fetch(radar, account):
    radar.fetcher = FakeFetcher("<main>Price</main>", "text/html", robots="User-agent: *\nDisallow: /pricing")
    source = webpage(radar, account)
    run = await radar.run_source(source.id)
    assert run.error_code == "ROBOTS_DENIED" and len(radar.fetcher.calls) == 1


async def test_source_update_resets_baseline_and_preserves_schedule(radar, account):
    radar.fetcher = FakeFetcher("<main>Price</main><article>Other content</article>", "text/html")
    source = webpage(radar, account)
    source = radar.set_schedule(source.id, ScheduleInput(cron="0 8 * * 1-5"))
    await radar.run_source(source.id)
    value = SourceInput(**source.model_dump(include=set(SourceInput.model_fields)))
    value.selector = "article"
    updated = radar.update_source(source.id, value)
    assert updated.schedule.cron == "0 8 * * 1-5"
    assert radar.store.snapshot(source.id) is None
    assert (await radar.run_source(source.id)).inserted == 0
    radar.store.claim_run(source.id)
    with pytest.raises(RadarError) as exc:
        radar.update_source(source.id, value)
    assert exc.value.code == "SOURCE_BUSY"


async def test_pause_while_collecting_is_not_lost(radar, account):
    source = radar.add_source(
        SourceInput(
            name="Jobs",
            kind="lever",
            account_id=account.id,
            url="https://api.lever.co/v0/postings/example?mode=json",
        )
    )
    radar.set_schedule(source.id, ScheduleInput())

    class PausingFetcher:
        async def fetch(self, url, **kwargs):
            radar.set_schedule(source.id, ScheduleInput(enabled=False))
            return "[]", "application/json"

    radar.fetcher = PausingFetcher()
    await radar.run_source(source.id)
    stored = radar.store.sources()[0]
    assert stored.schedule.enabled is False and stored.next_run_at is None


def test_webpage_requires_terms_review(radar, account):
    with pytest.raises(RadarError) as exc:
        radar.add_source(
            SourceInput(name="Page", kind="webpage", account_id=account.id, url="https://example.com")
        )
    assert exc.value.code == "SOURCE_REVIEW_REQUIRED"


async def test_due_schedule_claim_advances_and_pause_is_preserved(radar, account):
    radar.fetcher = FakeFetcher("[]")
    source = radar.add_source(
        SourceInput(
            name="Jobs",
            kind="lever",
            account_id=account.id,
            url="https://api.lever.co/v0/postings/example?mode=json",
        )
    )
    source = radar.set_schedule(source.id, ScheduleInput())
    source.next_run_at = utcnow() - timedelta(minutes=1)
    radar.store.save_source(source)
    a, b = await asyncio.gather(radar.run_due(), radar.run_due())
    assert len(a) + len(b) == 1
    assert radar.store.sources()[0].next_run_at > utcnow()
    radar.set_schedule(source.id, ScheduleInput(enabled=False))
    assert await radar.run_due() == []
