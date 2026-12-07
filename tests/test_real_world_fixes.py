from datetime import date, datetime, timezone

from src.collectors.official_site import order_sitemap_candidates
from src.collectors.publisher_rss import parse_publisher_feed
from src.collectors.xmlutil import parse_xml
from src.processing.dates import parse_dates
from src.processing.samples import run_samples
from src.reporting.report import build_report
from tests.fixtures_feed import NOW
from tests.test_publisher_rss import F

TODAY = date(2026, 12, 7)
LONG_AGO = datetime(2000, 1, 1)


def test_feed_with_html_entities_and_bare_ampersands_parses():
    """Regression: Inside Higher Ed feed failed with 'undefined entity'."""
    body = ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
            '<item><title>Tom &amp; Jerry &nbsp; learn&hellip; English</title><link>https://p.example.com/a?x=1&y=2</link>'
            '<pubDate>Sat, 05 Dec 2026 10:00:00 GMT</pubDate><description>AT&T &copy; 2026 &madeupentity; ok</description></item>'
            '</channel></rss>').encode()
    items, _ = parse_publisher_feed(body, F, 1, 10, now=NOW)
    assert len(items) == 1 and "Tom & Jerry" in items[0].title and "English" in items[0].title
    assert items[0].url.endswith("x=1&y=2")


def test_real_html_page_still_rejected():
    import xml.etree.ElementTree as ET
    import pytest
    with pytest.raises(ET.ParseError):
        parse_xml(b"<html><body><p>unclosed <b>tag</body>")


def test_sitemap_reads_pages_closest_to_requested_date_first():
    """Regression: newest-first reading never reached older dates (0 articles for 2026-12-03)."""
    entries = [(f"https://co.example.com/news/p{i}", f"2026-12-{d:02d}") for i, d in enumerate([7, 6, 6, 5, 4, 3, 3, 2, 1])]
    entries.append(("https://co.example.com/news/nodate", None))
    win = parse_dates("2026-12-03", TODAY)
    order = order_sitemap_candidates(entries, win, datetime(2026, 11, 30, tzinfo=timezone.utc))
    dates = [d.day if d else None for _, _, d in order]
    assert dates[:2] == [3, 3]                    # modified ON the requested date come first
    assert dates[2:6] == [4, 5, 6, 6]             # then closest after, ascending
    assert dates[-1] is None                      # undated last
    assert 2 not in dates and 1 not in dates      # modified before the date: cannot be published on it
    normal = order_sitemap_candidates(entries, None, datetime(2026, 12, 4, tzinfo=timezone.utc))
    assert [d.day for _, _, d in normal if d][:2] == [7, 6]    # normal mode stays newest-first


def test_report_explains_hidden_untagged_and_old_dates(wb):
    store, ids, _ = run_samples(wb)
    win = parse_dates("2026-12-05", TODAY)
    # make the export empty by asking for a date where only untagged articles exist
    from src.storage.db import ArticleTag, RawArticle
    from sqlalchemy import delete
    with store.session() as s:
        s.execute(delete(ArticleTag))
        s.commit()
    rep = build_report(store, wb, win, LONG_AGO)
    assert any("NO company match" in m and v > 0 for _, m, v in rep.rows)
    assert any("--include-untagged" in w for w in rep.warnings)
