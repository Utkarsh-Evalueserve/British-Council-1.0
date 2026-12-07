from datetime import datetime, timezone

import pytest

from src.collectors.http import PoliteFetcher
from src.collectors.official_site import (article_links, collect_official_sites, collect_site, discover,
                                          get_strategy, page_meta, parse_html)
from src.planning.planner import PlannedQuery
from src.storage.db import FetchLog, RawArticle, Store
from tests.test_collector import FakeResp

NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
Q = PlannedQuery("SC-9001", "CAP-036", "Duolingo", "GEO-001", "Global", "official_site", "High",
                 24, 7, 50, None, "https://co.example.com/", None)

RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>Company launches new course</title><link>https://co.example.com/news/launch</link>
<guid>1</guid><pubDate>Sat, 05 Dec 2026 10:00:00 GMT</pubDate><description>Short summary</description></item>
</channel></rss>"""
HOME_RSS = b'<html lang="en-GB"><head><link rel="alternate" type="application/rss+xml" href="/blog/rss.xml"></head><body></body></html>'
HOME_PLAIN = b'<html lang="de"><body><a href="/press">Press</a></body></html>'
ART = b"""<html><head><title>Fallback title</title><meta property="og:title" content="Big Product Announcement">
<meta name="description" content="A short description of the news."><meta property="article:published_time" content="2026-12-05T09:00:00Z">
<script type="application/ld+json">{"@type":"NewsArticle","datePublished":"2026-12-04T08:00:00+00:00"}</script></head></html>"""
SITEMAP = b"""<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>https://co.example.com/news/new-thing</loc><lastmod>2026-12-05</lastmod></url>
<url><loc>https://co.example.com/news/ancient</loc><lastmod>2025-01-01</lastmod></url>
<url><loc>https://co.example.com/about</loc><lastmod>2026-12-05</lastmod></url></urlset>"""
LISTING = b"""<html><body><nav><a href="/">Home</a><a href="/about">About us</a></nav>
<a href="/news/first-story-slug">Company opens a new learning centre in Madrid</a>
<a href="/news/second-story-slug">Company reports record number of active learners</a>
<a href="/news/third-story-slug">Company partners with university on research project</a>
<a href="https://other.com/x/y">External site link with a long descriptive title here</a></body></html>"""


class Router:
    """URL -> FakeResp. Unmapped URLs 404. robots.txt allows everything unless mapped."""
    def __init__(self, routes):
        self.headers, self.routes, self.calls = {}, dict(routes), []

    def get(self, url, timeout=None, **kw):
        self.calls.append(url)
        r = self.routes.get(url)
        if r is None:
            return FakeResp(404)
        return r if isinstance(r, FakeResp) else FakeResp(200, r)


def fx(routes):
    sess = Router(routes)
    return PoliteFetcher("TestBot/1.0", 5, 0, 2.0, True, (0, 0), sess, sleep=lambda s: None), sess


def test_discover_advertised_rss():
    f, _ = fx({"https://co.example.com/": HOME_RSS, "https://co.example.com/blog/rss.xml": RSS})
    st = discover(f, Q.url)
    assert st.kind == "rss" and st.endpoint.endswith("/blog/rss.xml") and st.language == "en-GB"


def test_discover_common_path_feed():
    f, _ = fx({"https://co.example.com/": HOME_PLAIN, "https://co.example.com/press": b"<html></html>",
               "https://co.example.com/feed/": RSS})
    assert discover(f, Q.url).kind == "rss"


def test_discover_sitemap():
    f, _ = fx({"https://co.example.com/": b"<html><body></body></html>", "https://co.example.com/sitemap.xml": SITEMAP})
    st = discover(f, Q.url)
    assert st.kind == "sitemap" and "news-like" in st.notes


def test_discover_page_links():
    f, _ = fx({"https://co.example.com/": HOME_PLAIN, "https://co.example.com/press": LISTING})
    st = discover(f, Q.url)
    assert st.kind == "page" and st.page_url.endswith("/press")


def test_discover_none():
    f, _ = fx({"https://co.example.com/": b"<html><body>hi</body></html>"})
    assert discover(f, Q.url).kind == "none"


def test_robots_blocked_site_is_not_touched():
    f, sess = fx({"https://co.example.com/robots.txt": FakeResp(200, text="User-agent: *\nDisallow: /"),
                  "https://co.example.com/": HOME_RSS})
    assert discover(f, Q.url).kind == "blocked"
    assert not [c for c in sess.calls if not c.endswith("robots.txt")]


@pytest.mark.parametrize("resp", [FakeResp(403), FakeResp(401),
                                  FakeResp(200, b"<html>Please complete the CAPTCHA to continue</html>")])
def test_login_bot_protection_not_bypassed(resp):
    f, sess = fx({"https://co.example.com/": resp})
    assert discover(f, Q.url).kind == "restricted"
    assert sess.calls.count("https://co.example.com/") == 1   # no retries/tricks


def test_page_meta_prefers_structured_date():
    m = page_meta(parse_html(ART))
    assert m["title"] == "Big Product Announcement" and m["description"].startswith("A short")
    assert m["published"].isoformat() == "2026-12-04T08:00:00+00:00"   # JSON-LD beats og tag


def test_article_links_filters_navigation_and_external():
    p = parse_html(LISTING)
    links = article_links(p, "https://co.example.com/press", Q.url)
    assert [u.rsplit("/", 1)[1] for u, _ in links] == ["first-story-slug", "second-story-slug", "third-story-slug"]


def test_collect_rss_company_attribution_and_dedup_by_known():
    store = Store("sqlite:///:memory:")
    f, _ = fx({"https://co.example.com/": HOME_RSS, "https://co.example.com/blog/rss.xml": RSS})
    run = store.start_run()
    stats = collect_official_sites([Q], f, store, run, 100, force=True)
    assert stats.articles_new == 1
    with store.session() as s:
        a = s.query(RawArticle).one()
        assert a.company_id == "CAP-036" and a.source_type == "official_site" and a.config_id == "SC-9001"
    again = collect_official_sites([Q], f, store, store.start_run(), 100, force=True)
    assert again.articles_new == 0                        # known URLs skipped; strategy cached
    assert store.get_strategy("SC-9001").kind == "rss"


def test_collect_sitemap_reads_title_and_date_from_page_tags():
    store = Store("sqlite:///:memory:")
    f, sess = fx({"https://co.example.com/": b"<html></html>", "https://co.example.com/sitemap.xml": SITEMAP,
                  "https://co.example.com/news/new-thing": ART})
    st = get_strategy(f, store, Q)
    items, dropped = collect_site(f, Q, st, store, 1, 50, now=NOW)
    assert [i.title for i in items] == ["Big Product Announcement"]
    assert items[0].published_at.isoformat() == "2026-12-04T08:00:00"
    assert not [c for c in sess.calls if c.endswith("/ancient") or c.endswith("/about")]   # outside window / not news


def test_collect_page_links_new_only():
    store = Store("sqlite:///:memory:")
    f, _ = fx({"https://co.example.com/": HOME_PLAIN, "https://co.example.com/press": LISTING})
    st = get_strategy(f, store, Q)
    items, _ = collect_site(f, Q, st, store, 1, 50, now=NOW)
    assert len(items) == 3 and items[0].title.startswith("Company opens")
    store.add_articles(items)
    assert collect_site(f, Q, st, store, 1, 50, now=NOW)[0] == []


def test_cadence_skips_recent_successes():
    store = Store("sqlite:///:memory:")
    f, sess = fx({"https://co.example.com/": HOME_RSS, "https://co.example.com/blog/rss.xml": RSS})
    collect_official_sites([Q], f, store, store.start_run(), 100)
    n = len(sess.calls)
    stats = collect_official_sites([Q], f, store, store.start_run(), 100)   # within 24h
    assert stats.queries_attempted == 0 and len(sess.calls) == n
    assert collect_official_sites([Q], f, store, store.start_run(), 100, force=True).queries_attempted == 1


def test_official_source_tag_in_pipeline(wb):
    from src.processing.entity_tagger import EntityTagger
    from src.processing.geo_tagger import GeoTagger
    from src.processing.pipeline import process_articles
    from sqlalchemy import select
    from src.storage.db import ArticleTag
    store = Store("sqlite:///:memory:")
    f, _ = fx({"https://co.example.com/": HOME_RSS, "https://co.example.com/blog/rss.xml": RSS})
    collect_official_sites([Q], f, store, store.start_run(), 100, force=True)
    process_articles(store, EntityTagger(wb), GeoTagger(wb))
    with store.session() as s:
        t = s.scalars(select(ArticleTag)).one()
    assert t.company_id == "CAP-036" and t.relationship_type == "OFFICIAL_SOURCE" and t.confidence == 1.0


def test_news_page_matching_is_whole_word():
    """Regression from a real site: '/step-1-express-your-interest/' must not match 'press'."""
    from src.collectors.official_site import _news_pages
    html = (b'<a href="/why-choose-us/join/step-1-express-your-interest/">Express your interest</a>'
            b'<a href="/newsletter-signup">Newsletter</a><a href="/immediate-help">Immediate help</a>')
    assert _news_pages(parse_html(html), "https://co.example.com/", "https://co.example.com/") == []
    ok = b'<a href="/press">Press</a><a href="/media-centre">Media centre</a>'
    assert _news_pages(parse_html(ok), "https://co.example.com/", "https://co.example.com/")[0].endswith("/press")


def test_other_locale_news_page_ranks_lower():
    from src.collectors.official_site import _news_pages
    html = b'<a href="/es/blog/">Blog</a><a href="/blog/">Blog</a>'
    pages = _news_pages(parse_html(html), "https://co.example.com/", "https://co.example.com/")
    assert pages[0] == "https://co.example.com/blog/"


def test_http_202_is_treated_as_restricted_not_error():
    f, _ = fx({"https://co.example.com/": FakeResp(202, b"")})
    assert discover(f, Q.url).kind == "restricted"
