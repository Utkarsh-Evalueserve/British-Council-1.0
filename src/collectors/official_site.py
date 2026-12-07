"""Official-site collector: discover how to follow a company site, then collect new items.

Strategy order (cheapest and most polite first): RSS/Atom feed -> sitemap -> newsroom page links.
Respects robots.txt on every request, never works around 401/403/CAPTCHA, stores metadata only
(title, URL, date, short description) and never page bodies.
"""
from __future__ import annotations

import json
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import requests

from src.planning.planner import PlannedFeed, PlannedQuery
from src.processing.normalise import canonicalize_url, domain_of, parse_pub_date, strip_html
from src.storage.db import FetchLog, RawArticle, SiteStrategy, Store, utcnow
from .google_news_rss import CollectStats
from .http import PoliteFetcher, RobotsDisallowed
from .publisher_rss import parse_publisher_feed
from .xmlutil import parse_xml

log = logging.getLogger(__name__)

NEWS_WORDS = ("newsroom", "press", "media", "news", "blog", "stories", "announcements", "insights")
COMMON_FEED_PATHS = ("/feed/", "/feed", "/rss.xml", "/rss", "/news/feed/", "/news/rss.xml", "/blog/feed/")
MAX_PROBES = 7              # extra requests allowed while discovering one site
MAX_PAGE_META = 10          # page fetches per site per run to read title/date tags
MAX_PAGE_META_DATED = 30    # larger budget when the user asked for exact dates
MAX_BODY = 600_000          # bytes parsed from any page
SNIPPET_CHARS = 300
_SKIP_EXT = re.compile(r"\.(jpg|jpeg|png|gif|svg|webp|css|js|zip|mp4|mp3|ico)(\?|$)", re.I)
_CAPTCHA = re.compile(r"captcha|are you a robot|verify you are human|access denied", re.I)


# ----------------------------------------------------------------------------- HTML parsing
class PageParser(HTMLParser):
    """Collects <html lang>, <title>, <meta>, <link>, <a> text and JSON-LD blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lang: str | None = None
        self.title = ""
        self.meta: dict[str, str] = {}
        self.links: list[dict] = []     # <link> tags
        self.anchors: list[tuple[str, str]] = []
        self.jsonld: list[str] = []
        self._in_title = False
        self._a_href: str | None = None
        self._a_text: list[str] = []
        self._in_ld = False
        self._ld: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        a = {k: (v or "") for k, v in attrs}
        if tag == "html":
            self.lang = a.get("lang") or None
        elif tag == "title":
            self._in_title = True
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and "content" in a:
                self.meta.setdefault(key, a["content"])
        elif tag == "link":
            self.links.append(a)
        elif tag == "a" and a.get("href"):
            self._a_href, self._a_text = a["href"], []
        elif tag == "script" and "ld+json" in a.get("type", "").lower():
            self._in_ld, self._ld = True, []

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif tag == "a" and self._a_href is not None:
            self.anchors.append((self._a_href, re.sub(r"\s+", " ", "".join(self._a_text)).strip()))
            self._a_href = None
        elif tag == "script" and self._in_ld:
            self.jsonld.append("".join(self._ld))
            self._in_ld = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if self._a_href is not None:
            self._a_text.append(data)
        if self._in_ld:
            self._ld.append(data)


def parse_html(body: bytes) -> PageParser:
    p = PageParser()
    try:
        p.feed(body[:MAX_BODY].decode("utf-8", errors="replace"))
    except Exception as exc:  # malformed markup must never abort a run
        log.warning("HTML parse problem: %s", exc)
    return p


def _same_site(url: str, seed: str) -> bool:
    a, b = domain_of(url), domain_of(seed)
    return bool(a and b and (a == b or a.endswith("." + b) or b.endswith("." + a)))


def _jsonld_date(blocks: list[str]) -> str | None:
    """Structured datePublished from JSON-LD (preferred by rule Q-001)."""
    def walk(o):
        if isinstance(o, dict):
            if o.get("datePublished"):
                yield str(o["datePublished"])
            for v in o.values():
                yield from walk(v)
        elif isinstance(o, list):
            for v in o:
                yield from walk(v)
    for b in blocks:
        try:
            for d in walk(json.loads(b)):
                return d
        except ValueError:
            continue
    return None


def _iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return parse_pub_date(raw)
    dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return None if dt > datetime.now(timezone.utc) + timedelta(days=1) else dt.astimezone(timezone.utc)


def page_meta(p: PageParser) -> dict:
    """Title, description and published date from structured tags only (no body text)."""
    title = (p.meta.get("og:title") or p.title or "").strip()
    desc = (p.meta.get("og:description") or p.meta.get("description") or "").strip()
    raw_date = (_jsonld_date(p.jsonld) or p.meta.get("article:published_time")
                or p.meta.get("og:published_time") or p.meta.get("date") or p.meta.get("pubdate"))
    return {"title": re.sub(r"\s+", " ", title), "description": strip_html(desc)[:SNIPPET_CHARS] or None,
            "published": _iso(raw_date)}


def article_links(p: PageParser, base_url: str, seed: str, limit: int = 200) -> list[tuple[str, str]]:
    """Plausible article links on a listing page: same site, descriptive anchor text, not navigation."""
    out, seen = [], set()
    base_canon = canonicalize_url(base_url)
    for href, text in p.anchors:
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")) or _SKIP_EXT.search(href):
            continue
        url = urljoin(base_url, href)
        if not url.startswith("http") or not _same_site(url, seed):
            continue
        canon = canonicalize_url(url)
        if canon in seen or canon == base_canon:
            continue
        words = text.split()
        path = urlsplit(url).path.strip("/")
        if not (25 <= len(text) <= 220 and len(words) >= 4 and path.count("/") >= 1 or
                25 <= len(text) <= 220 and len(words) >= 4 and "-" in path):
            continue
        seen.add(canon)
        out.append((url, text))
        if len(out) >= limit:
            break
    return out


# ----------------------------------------------------------------------------- discovery
@dataclass
class Strategy:
    kind: str                     # rss | sitemap | page | none | blocked | restricted | error
    endpoint: str | None = None
    page_url: str | None = None
    language: str | None = None
    notes: str = ""


def _fetch(fetcher: PoliteFetcher, url: str):
    """GET returning (result|None, problem). problem in {None,'blocked','restricted','error:..'}."""
    try:
        r = fetcher.get(url)
    except RobotsDisallowed:
        return None, "blocked"
    except requests.RequestException as exc:
        return None, f"error: {type(exc).__name__}"
    if r.status in (401, 403, 407, 202):   # 202 on a page request is typically a bot-challenge placeholder
        return r, "restricted"
    if r.status != 200:
        return r, f"error: HTTP {r.status}"
    if len(r.body) < 4000 and _CAPTCHA.search(r.body.decode("utf-8", "replace")):
        return r, "restricted"
    return r, None


def _feed_ok(body: bytes) -> bool:
    try:
        return parse_xml(body).tag.split("}")[-1].lower() in {"rss", "feed", "rdf"}
    except ET.ParseError:
        return False


_LOCALE = re.compile(r"^[a-z]{2}(-[a-z]{2})?$")


def _tokens(text: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", text.lower()) if t]


def _news_pages(p: PageParser, base: str, seed: str) -> list[str]:
    """Likely newsroom/press/blog pages linked from a page. Whole-word matching only
    (so 'express' never matches 'press'); a page in a different locale than the seed ranks lower."""
    seed_first = (urlsplit(seed).path.strip("/").split("/") or [""])[0].lower()
    scored = []
    for href, text in p.anchors:
        url = urljoin(base, href)
        if href.startswith(("#", "mailto:", "tel:", "javascript:")) or not _same_site(url, seed):
            continue
        path = urlsplit(url).path
        toks = set(_tokens(path)) | set(_tokens(text))
        first = (path.strip("/").split("/") or [""])[0].lower()
        foreign = bool(_LOCALE.match(first)) and first != seed_first
        for rank, w in enumerate(NEWS_WORDS):
            if w in toks and len(text) <= 40:
                scored.append((foreign, rank, len(path), url))
                break
    seen, out = set(), []
    for *_, u in sorted(scored):
        if canonicalize_url(u) not in seen:
            seen.add(canonicalize_url(u))
            out.append(u)
    return out[:2]


def _sitemap_entries(body: bytes) -> tuple[list[str], list[tuple[str, str | None]]]:
    """Returns (child sitemap URLs, [(page url, lastmod)])."""
    try:
        root = parse_xml(body)
    except ET.ParseError:
        return [], []
    ns = lambda e: e.tag.split("}")[-1]  # noqa: E731
    kids, pages = [], []
    for el in root:
        loc = next((c.text.strip() for c in el if ns(c) == "loc" and c.text), None)
        mod = next((c.text.strip() for c in el if ns(c) == "lastmod" and c.text), None)
        if not loc:
            continue
        (kids if ns(root) == "sitemapindex" else pages).append(loc if ns(root) == "sitemapindex" else (loc, mod))
    return kids, pages


_NEWS_PATH = re.compile(r"/(news|press|media|blog|stories|article|articles|insights|announcements|"
                        r"newsroom|press-release|press-releases)(/|-)", re.I)


def _newsy(entries: list[tuple[str, str | None]]) -> list[tuple[str, str | None]]:
    return [(u, m) for u, m in entries if _NEWS_PATH.search(urlsplit(u).path + "/")]


def discover(fetcher: PoliteFetcher, seed_url: str) -> Strategy:
    """Decide how to follow a site. Makes at most ~MAX_PROBES + a few requests."""
    r, problem = _fetch(fetcher, seed_url)
    if problem == "blocked":
        return Strategy("blocked", notes="robots.txt disallows the seed URL")
    if problem == "restricted":
        return Strategy("restricted", notes="login/bot protection (401/403/CAPTCHA); not bypassed")
    if problem:
        return Strategy("error", notes=problem)
    base = r.final_url or seed_url
    home = parse_html(r.body)
    lang = home.lang
    probes = 0

    def try_feed(url: str) -> Strategy | None:
        nonlocal probes
        probes += 1
        fr, prob = _fetch(fetcher, url)
        if prob is None and fr is not None and _feed_ok(fr.body):
            return Strategy("rss", endpoint=fr.final_url or url, language=lang, notes="feed")
        return None

    def advertised(p: PageParser, page_url: str) -> list[str]:
        return [urljoin(page_url, l.get("href", "")) for l in p.links
                if "alternate" in l.get("rel", "").lower()
                and any(t in l.get("type", "").lower() for t in ("rss", "atom"))]

    pages = _news_pages(home, base, seed_url)
    for u in advertised(home, base):
        if (s := try_feed(u)):
            return s
    news_parsers: list[tuple[str, PageParser]] = []
    for pu in pages:
        nr, prob = _fetch(fetcher, pu)
        if prob is None and nr is not None:
            np_ = parse_html(nr.body)
            news_parsers.append((nr.final_url or pu, np_))
            for u in advertised(np_, nr.final_url or pu):
                if (s := try_feed(u)):
                    return s
    origin = f"{urlsplit(base).scheme}://{urlsplit(base).netloc}"
    for path in COMMON_FEED_PATHS:
        if probes >= MAX_PROBES:
            break
        if (s := try_feed(origin + path)):
            return s
    # sitemap
    for sm in list(dict.fromkeys(fetcher.site_maps(origin) + [origin + "/sitemap.xml"]))[:3]:
        sr, prob = _fetch(fetcher, sm)
        if prob is not None or sr is None:
            continue
        kids, entries = _sitemap_entries(sr.body)
        for kid in sorted(kids, key=lambda k: not _NEWS_PATH.search(k + "/"))[:2]:
            kr, kp = _fetch(fetcher, kid)
            if kp is None and kr is not None:
                entries += _sitemap_entries(kr.body)[1]
        if _newsy(entries):
            return Strategy("sitemap", endpoint=sm, language=lang,
                            notes=f"{len(_newsy(entries))} news-like URLs")
    # newsroom page links
    for pu, np_ in news_parsers + [(base, home)]:
        if len(article_links(np_, pu, seed_url)) >= 3:
            return Strategy("page", page_url=pu, language=lang, notes="link list on page")
    return Strategy("none", language=lang, notes="no feed, sitemap or newsroom list found")


# ----------------------------------------------------------------------------- collection
def _row(q: PlannedQuery, run_id: int, title: str, url: str, published: datetime | None,
         snippet: str | None, lang: str | None, guid: str | None = None) -> RawArticle:
    return RawArticle(
        run_id=run_id, source_key=q.config_id, config_id=q.config_id, feed_id=None,
        company_id=q.company_id, geography_id=q.geography_id, source_type="official_site",
        collection_method="free", guid=guid or url, title=title, url=url,
        canonical_url=canonicalize_url(url), source_name=q.monitoring_group,
        publisher_domain=domain_of(url), snippet=snippet,
        published_at=published.astimezone(timezone.utc).replace(tzinfo=None) if published else None,
        query_language=(lang or q.language or "").split("-")[0] or None)


def _enrich(fetcher: PoliteFetcher, q: PlannedQuery, run_id: int, candidates: list[tuple[str, str | None, datetime | None]],
            cutoff: datetime, lang: str | None, known: set[str], window=None,
            max_reads: int = MAX_PAGE_META) -> tuple[list[RawArticle], int]:
    """Read title/date tags for up to ``max_reads`` new URLs; apply the lookback or exact-date window."""
    out, dropped, fetched = [], 0, 0
    for url, anchor_text, hint_date in candidates:
        if canonicalize_url(url) in known:
            continue
        title, desc, published = anchor_text, None, hint_date
        if fetched < max_reads:
            fetched += 1
            r, prob = _fetch(fetcher, url)
            if prob is None and r is not None:
                meta = page_meta(parse_html(r.body))
                title = meta["title"] or title
                desc, published = meta["description"], meta["published"] or published
        if not title:
            continue
        if window is not None:
            if not window.contains(published):
                dropped += 1
                continue
        elif published is not None and published < cutoff:
            dropped += 1
            continue
        out.append(_row(q, run_id, title, url, published, desc, lang))
    return out, dropped


def collect_site(fetcher: PoliteFetcher, q: PlannedQuery, st: Strategy, store: Store, run_id: int,
                 max_results: int, now: datetime | None = None, window=None) -> tuple[list[RawArticle], int]:
    """Collect new items for one site using its cached strategy. Returns (articles, dropped)."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=q.lookback_days)
    known = store.known_urls(q.config_id)
    if st.kind == "rss":
        r, prob = _fetch(fetcher, st.endpoint)
        if prob:
            raise requests.RequestException(prob)
        feed = PlannedFeed(q.config_id, q.monitoring_group, st.endpoint, q.geography_id,
                           st.language or q.language, q.priority, q.cadence_hours, q.lookback_days, max_results)
        items, dropped = parse_publisher_feed(r.body, feed, run_id, max_results, now=now, window=window)
        for it in items:
            it.source_key, it.config_id, it.feed_id, it.company_id = q.config_id, q.config_id, None, q.company_id
            it.source_type, it.source_name = "official_site", q.monitoring_group
        return [i for i in items if i.canonical_url not in known], dropped
    if st.kind == "sitemap":
        r, prob = _fetch(fetcher, st.endpoint)
        if prob:
            raise requests.RequestException(prob)
        kids, entries = _sitemap_entries(r.body)
        for kid in sorted(kids, key=lambda k: not _NEWS_PATH.search(k + "/"))[:2]:
            kr, kp = _fetch(fetcher, kid)
            if kp is None and kr is not None:
                entries += _sitemap_entries(kr.body)[1]
        cands = order_sitemap_candidates(_newsy(entries), window, cutoff)
        items, dropped = _enrich(fetcher, q, run_id, cands[:max_results], cutoff, st.language, known, window,
                                 MAX_PAGE_META_DATED if window is not None else MAX_PAGE_META)
        return items, dropped
    if st.kind == "page":
        r, prob = _fetch(fetcher, st.page_url)
        if prob:
            raise requests.RequestException(prob)
        links = article_links(parse_html(r.body), r.final_url or st.page_url, q.url or st.page_url)
        cands = [(u, t, None) for u, t in links[:max_results]]
        return _enrich(fetcher, q, run_id, cands, cutoff, st.language, known, window,
                       MAX_PAGE_META_DATED if window is not None else MAX_PAGE_META)
    return [], 0


def order_sitemap_candidates(entries: list[tuple[str, str | None]], window, cutoff: datetime
                             ) -> list[tuple[str, str, datetime | None]]:
    """Which sitemap pages to read first.

    A page's lastmod is on or after its publish date. With exact dates, pages whose lastmod falls ON a selected
    date come first, then pages modified shortly after (closest first), then pages without lastmod; pages last
    modified before the first selected date cannot have been published on it and are skipped.
    Without exact dates: newest first, inside the lookback window.
    """
    dated: list[tuple[str, datetime | None]] = [(u, _iso(m)) for u, m in entries]
    if window is None:
        keep = [(u, d) for u, d in dated if d is None or d >= cutoff]
        keep.sort(key=lambda c: c[1] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        return [(u, "", d) for u, d in keep]
    far = datetime.max.replace(tzinfo=timezone.utc)
    def rank(c):
        u, d = c
        if d is None:
            return (2, far)
        return (0, d) if window.contains(d) else (1, d)
    keep = [(u, d) for u, d in dated if d is None or d >= window.start]
    keep.sort(key=rank)
    return [(u, "", d) for u, d in keep]


def _stale(row: SiteStrategy, now: datetime) -> bool:
    age = now - row.discovered_at
    limits = {"rss": 30, "sitemap": 30, "page": 14, "none": 7, "blocked": 30, "restricted": 30, "error": 1}
    return age > timedelta(days=limits.get(row.kind, 7)) or (row.fail_count >= 3 and row.kind in {"rss", "sitemap", "page"})


def get_strategy(fetcher: PoliteFetcher, store: Store, q: PlannedQuery, refresh: bool = False) -> Strategy:
    """Cached discovery (re-run when stale, failing, or refresh=True)."""
    now = utcnow().replace(tzinfo=None)
    row = store.get_strategy(q.config_id)
    if row is None or refresh or _stale(row, now):
        s = discover(fetcher, q.url)
        store.save_strategy(SiteStrategy(config_id=q.config_id, kind=s.kind, endpoint=s.endpoint,
                                         page_url=s.page_url, language=s.language, notes=s.notes,
                                         discovered_at=now, fail_count=0))
        return s
    return Strategy(row.kind, row.endpoint, row.page_url, row.language, row.notes)


def _is_due(store: Store, key: str, hours: int, force: bool) -> bool:
    if force:
        return True
    last = store.last_ok(key)
    return last is None or utcnow().replace(tzinfo=None) - last >= timedelta(hours=hours)


def collect_official_sites(queries: list[PlannedQuery], fetcher: PoliteFetcher, store: Store, run_id: int,
                           default_max_results: int, force: bool = False, window=None) -> CollectStats:
    """Run each enabled official_site config that is due (always, when exact dates are given)."""
    stats = CollectStats()
    force = force or window is not None
    for q in queries:
        if q.source_type != "official_site" or not q.url:
            continue
        if not _is_due(store, q.config_id, q.cadence_hours, force):
            log.info("%s not due yet (cadence %dh)", q.config_id, q.cadence_hours)
            continue
        stats.queries_attempted += 1
        row = FetchLog(run_id=run_id, config_id=q.config_id, company_id=q.company_id,
                       geography_id=q.geography_id, url=q.url, outcome="ok",
                       source_type="official_site")
        try:
            st = get_strategy(fetcher, store, q)
            row.url = st.endpoint or st.page_url or q.url
            if st.kind in {"blocked", "restricted", "error", "none"}:
                row.outcome = {"blocked": "robots_disallowed", "restricted": "access_restricted"}.get(st.kind, st.kind)
                row.error = st.notes
                stats.robots_blocked += st.kind == "blocked"
                if st.kind in {"error"}:
                    stats.errors += 1
                    stats.error_messages.append(f"{q.config_id}: {st.notes}")
            else:
                items, dropped = collect_site(fetcher, q, st, store, run_id, min(q.max_results, default_max_results), window=window)
                row.items_found = len(items)
                row.items_new = store.add_articles(items)
                stats.queries_ok += 1
                stats.articles_found += len(items)
                stats.articles_new += row.items_new
                stats.outside_lookback += dropped
        except (requests.RequestException, ET.ParseError) as exc:
            row.outcome, row.error = "error", f"{type(exc).__name__}: {exc}"
            stats.errors += 1
            stats.error_messages.append(f"{q.config_id}: {exc}")
            prev = store.get_strategy(q.config_id)
            if prev is not None:
                prev.fail_count += 1
                store.save_strategy(prev)
            log.error("%s failed: %s", q.config_id, exc)
        store.add_fetch_log(row)
    return stats
