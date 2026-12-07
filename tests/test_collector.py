import pytest
import requests

from src.collectors.google_news_rss import collect_google_news, parse_feed
from src.collectors.http import PoliteFetcher
from src.planning.planner import PlannedQuery
from src.processing.normalise import canonicalize_url, domain_of, parse_pub_date
from src.storage.db import RawArticle, Store
from tests.fixtures_feed import FEED, NOW

Q = PlannedQuery("SC-0001", "CAP-036", "Duolingo", "GEO-001", "Global", "google_news_rss", "High",
                 24, 7, 100, '"Duolingo"', "https://news.google.com/rss/search?q=Duolingo", "en")


class FakeResp:
    def __init__(self, status=200, content=b"", text=""):
        self.status_code, self.content, self.text = status, content, text


class FakeSession:
    """Scripted session: robots.txt response + queue of feed responses."""
    def __init__(self, robots, feeds):
        self.headers, self.robots, self.feeds, self.calls = {}, robots, list(feeds), []

    def get(self, url, timeout=None, **kw):
        self.calls.append(url)
        if url.endswith("/robots.txt"):
            return self.robots
        r = self.feeds.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def fetcher(session, sleeps=None):
    return PoliteFetcher("TestBot/1.0", 5, 2, 2.0, True, (0, 0), session,
                         sleep=(sleeps.append if sleeps is not None else lambda s: None))


ALLOW = FakeResp(404)


def test_parse_feed_lookback_and_future():
    items, dropped = parse_feed(FEED, Q, 1, 100, now=NOW)
    assert dropped == 1                      # Jan 2026 outside 7-day lookback
    assert [i.guid for i in items] == ["AAA", "CCC"]
    first = items[0]
    assert first.title == "Duolingo sued by investors"
    assert first.publisher_domain == "finance.yahoo.com"
    assert first.config_id == "SC-0001" and first.collection_method == "free"
    assert items[1].published_at is None  # impossible future date is not stored as a valid date


def test_max_results_cap():
    items, _ = parse_feed(FEED, Q, 1, 1, now=NOW)
    assert len(items) == 1


def test_collect_stores_and_dedups_per_config():
    store = Store("sqlite:///:memory:")
    run = store.start_run()
    sess = FakeSession(ALLOW, [FakeResp(200, FEED), FakeResp(200, FEED)])
    stats = collect_google_news([Q, Q], fetcher(sess), store, run, 100)
    assert stats.queries_ok == 2 and stats.articles_new == stats.articles_found // 2
    with store.session() as s:
        assert s.query(RawArticle).count() == stats.articles_new


def test_robots_disallow_blocks_and_logs():
    store = Store("sqlite:///:memory:")
    robots = FakeResp(200, text="User-agent: *\nDisallow: /")
    sess = FakeSession(robots, [])
    stats = collect_google_news([Q], fetcher(sess), store, store.start_run(), 100)
    assert stats.robots_blocked == 1 and stats.articles_found == 0
    assert not [c for c in sess.calls if "rss/search" in c]  # never fetched the feed


def test_retry_with_exponential_backoff():
    sleeps: list[float] = []
    sess = FakeSession(ALLOW, [FakeResp(503), requests.ConnectionError("boom"), FakeResp(200, FEED)])
    res = fetcher(sess, sleeps).get(Q.url)
    assert res.status == 200 and res.attempts == 3
    assert 2.0 in sleeps and 4.0 in sleeps


def test_http_error_recorded():
    store = Store("sqlite:///:memory:")
    sess = FakeSession(ALLOW, [FakeResp(404)])
    stats = collect_google_news([Q], fetcher(sess), store, store.start_run(), 100)
    assert stats.errors == 1 and stats.queries_ok == 0


def test_canonical_url_rules():
    u = canonicalize_url("HTTPS://Example.com:443/a/b?utm_source=x&b=2&a=1&gclid=z#frag")
    assert u == "https://example.com/a/b?a=1&b=2"
    assert domain_of("https://www.Example.com/x") == "example.com"


def test_future_date_rejected():
    assert parse_pub_date("Fri, 01 Jan 2027 00:00:00 GMT", now=NOW) is None
    assert parse_pub_date("garbage", now=NOW) is None


def test_retry_after_header_is_obeyed_up_to_a_limit():
    class R(FakeResp):
        def __init__(self, status, ra):
            super().__init__(status)
            self.headers = {"Retry-After": ra}

    sleeps: list[float] = []
    sess = FakeSession(ALLOW, [R(429, "30"), R(429, "9999"), FakeResp(200, FEED)])
    assert fetcher(sess, sleeps).get(Q.url).status == 200
    assert 30.0 in sleeps and 120.0 in sleeps and 9999.0 not in sleeps
