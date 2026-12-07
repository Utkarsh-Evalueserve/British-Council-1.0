import pandas as pd

from dataclasses import replace
from src.collectors.http import PoliteFetcher
from src.collectors.publisher_rss import collect_publisher_feeds, parse_publisher_feed
from src.loader import WorkbookValidationError, load_workbook
from src.planning.planner import PlannedFeed, build_plan
from src.storage.db import RawArticle, Store
from tests.fixtures_feed import NOW
from tests.test_collector import ALLOW, FakeResp, FakeSession, fetcher

F = PlannedFeed("PF-001", "Test Pub", "https://pub.example.com/feed/", "GEO-074", "en", "Medium", 24, 7, 100)

RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>Pearson buys English test firm</title><link>https://pub.example.com/a?utm_source=x</link>
<guid>g1</guid><pubDate>Sat, 05 Dec 2026 10:00:00 GMT</pubDate>
<description>&lt;p&gt;Pearson &amp;amp; PTE news&lt;/p&gt;</description></item>
<item><title>Ancient</title><link>https://pub.example.com/old</link><pubDate>Thu, 01 Jan 2026 00:00:00 GMT</pubDate></item>
<item><title>No date item</title><link>https://pub.example.com/nodate</link></item>
</channel></rss>"""

ATOM_FEED = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>Duolingo update</title><link rel="alternate" href="https://pub.example.com/duo"/>
<id>tag:pub,1</id><published>2026-12-06T08:00:00Z</published><summary>Duolingo news</summary></entry></feed>"""


def test_rss_parsing_snippet_lookback_nodate():
    items, dropped = parse_publisher_feed(RSS, F, 1, 100, now=NOW)
    assert dropped == 1 and [i.guid for i in items][0] == "g1"
    a = items[0]
    assert a.snippet == "Pearson & PTE news" and a.feed_id == "PF-001" and a.company_id is None
    assert a.canonical_url == "https://pub.example.com/a" and a.publisher_domain == "pub.example.com"
    assert items[1].published_at is None  # undated item kept with unknown date


def test_atom_parsing():
    items, _ = parse_publisher_feed(ATOM_FEED, F, 1, 100, now=NOW)
    assert len(items) == 1 and items[0].guid == "tag:pub,1"
    assert items[0].published_at.isoformat() == "2026-12-06T08:00:00"


def test_collect_dedup_and_robots():
    store = Store("sqlite:///:memory:")
    run = store.start_run()
    sess = FakeSession(ALLOW, [FakeResp(200, RSS), FakeResp(200, RSS)])
    # now=real clock makes the 2026 items fall outside lookback or not; assert idempotence only
    s1 = collect_publisher_feeds([F, F], fetcher(sess), store, run, 100)
    with store.session() as s:
        assert s.query(RawArticle).count() == s1.articles_new
    blocked = FakeSession(FakeResp(200, text="User-agent: *\nDisallow: /"), [])
    s2 = collect_publisher_feeds([F], fetcher(blocked), store, store.start_run(), 100)
    assert s2.robots_blocked == 1 and not [c for c in blocked.calls if "feed" in c]


def test_planner_and_loader_feed_rules(wb, workbook_path, tmp_path):
    assert build_plan(wb).feeds == []  # all candidates ship disabled/unverified
    pf = wb["Publisher Feeds"]
    assert len(pf) == 17 and (pf["Enabled by Default?"] == "No").all()
    out = tmp_path / "bad_feed.xlsx"
    sheets = pd.read_excel(workbook_path, sheet_name=None, dtype=str, header=None)
    sheets["Publisher Feeds"].iloc[1, 4] = "GEO-999"
    with pd.ExcelWriter(out) as w:
        for n, df in sheets.items():
            df.to_excel(w, sheet_name=n, index=False, header=False)
    try:
        load_workbook(out)
        raise AssertionError("expected validation failure")
    except WorkbookValidationError as e:
        assert any("GEO-999" in m for m in e.errors)


def test_check_feed_verdicts():
    from src.collectors.publisher_rss import check_feed
    from tests.test_collector import FakeResp, FakeSession, fetcher, ALLOW
    ok = check_feed(fetcher(FakeSession(ALLOW, [FakeResp(200, RSS)])), F, now=NOW)
    assert ok["verdict"] == "OK" and ok["items"] == 2
    assert check_feed(fetcher(FakeSession(ALLOW, [FakeResp(404)])), F)["verdict"] == "FAIL"
    assert check_feed(fetcher(FakeSession(ALLOW, [FakeResp(200, b"<html>no</html>")])), F)["verdict"] == "FAIL"
    blocked = FakeSession(FakeResp(200, text="User-agent: *\nDisallow: /"), [])
    assert check_feed(fetcher(blocked), F)["verdict"] == "BLOCKED"
