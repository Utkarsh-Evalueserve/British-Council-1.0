"""Publisher RSS/Atom collector (free source). Stores metadata only; tagging happens later."""
from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import requests

from src.planning.planner import PlannedFeed
from src.processing.normalise import canonicalize_url, domain_of, parse_pub_date, strip_html
from src.storage.db import FetchLog, RawArticle, Store
from .google_news_rss import CollectStats
from .http import PoliteFetcher, RobotsDisallowed
from .xmlutil import parse_xml

log = logging.getLogger(__name__)
ATOM = "{http://www.w3.org/2005/Atom}"
SNIPPET_CHARS = 300


def _atom_link(entry: ET.Element) -> str:
    links = entry.findall(f"{ATOM}link")
    pick = next((l for l in links if l.get("rel") in (None, "alternate")), links[0] if links else None)
    return (pick.get("href") or "").strip() if pick is not None else ""


def _iso_to_rfc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_publisher_feed(xml_bytes: bytes, feed: PlannedFeed, run_id: int, max_results: int,
                         now: datetime | None = None, window=None) -> tuple[list[RawArticle], int]:
    """Parse RSS 2.0 or Atom into RawArticle rows. Returns (articles, dropped_outside_lookback).

    Items with no date are kept (date unknown) so recall is not lost; items dated
    beyond clock skew are kept with date None (Q-001). Snippet is truncated feed text.
    With ``window`` (a DateSelection) only items published on those exact dates are kept and the
    lookback is ignored; undated items are excluded and counted in the returned total.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=feed.lookback_days)
    root = parse_xml(xml_bytes)
    if root.tag.split("}")[-1].lower() not in {"rss", "feed", "rdf"}:
        raise ET.ParseError(f"root element <{root.tag}> is not RSS/Atom")
    nodes = [(n, False) for n in root.iter("item")] + [(n, True) for n in root.iter(f"{ATOM}entry")]
    out: list[RawArticle] = []
    dropped = 0
    for node, is_atom in nodes:
        if len(out) >= max_results:
            break
        if is_atom:
            title = node.findtext(f"{ATOM}title") or ""
            link = _atom_link(node)
            guid = (node.findtext(f"{ATOM}id") or link).strip()
            raw_date = node.findtext(f"{ATOM}published") or node.findtext(f"{ATOM}updated")
            published = _iso_to_rfc(raw_date)
            if published and published > now + timedelta(days=1):
                published = None
            summary = node.findtext(f"{ATOM}summary") or ""
        else:
            title = node.findtext("title") or ""
            link = (node.findtext("link") or "").strip()
            guid = (node.findtext("guid") or link).strip()
            published = parse_pub_date(node.findtext("pubDate") or node.findtext(
                "{http://purl.org/dc/elements/1.1/}date"), now=now)
            summary = node.findtext("description") or ""
        title = strip_html(title)
        if not link or not title:
            continue
        if window is not None:
            if not window.contains(published):
                dropped += 1
                continue
        elif published is not None and published < cutoff:
            dropped += 1
            continue
        snippet = strip_html(summary)[:SNIPPET_CHARS] or None
        out.append(RawArticle(
            run_id=run_id, source_key=feed.feed_id, feed_id=feed.feed_id, config_id=None,
            company_id=None, geography_id=feed.geography_id, source_type="publisher_rss",
            collection_method="free", guid=guid or link, title=title, url=link,
            canonical_url=canonicalize_url(link), source_name=feed.publisher,
            publisher_domain=domain_of(link), snippet=snippet,
            published_at=published.astimezone(timezone.utc).replace(tzinfo=None) if published else None,
            query_language=feed.language,
        ))
    return out, dropped


def collect_publisher_feeds(feeds: list[PlannedFeed], fetcher: PoliteFetcher, store: Store,
                            run_id: int, default_max_results: int, window=None) -> CollectStats:
    """Fetch each enabled feed once, store items, log every outcome."""
    stats = CollectStats()
    for f in feeds:
        stats.queries_attempted += 1
        row = FetchLog(run_id=run_id, feed_id=f.feed_id, geography_id=f.geography_id,
                       url=f.url, outcome="ok", source_type="publisher_rss")
        try:
            res = fetcher.get(f.url)
            row.http_status = res.status
            if res.status != 200:
                row.outcome, row.error = "http_error", f"HTTP {res.status}"
                stats.errors += 1
                stats.error_messages.append(f"{f.feed_id} {f.publisher}: HTTP {res.status}")
            else:
                items, dropped = parse_publisher_feed(
                    res.body, f, run_id, min(f.max_results, default_max_results), window=window)
                row.items_found = len(items)
                row.items_new = store.add_articles(items)
                stats.queries_ok += 1
                stats.articles_found += len(items)
                stats.articles_new += row.items_new
                stats.outside_lookback += dropped
        except RobotsDisallowed:
            row.outcome, row.error = "robots_disallowed", "robots.txt disallows this URL"
            stats.robots_blocked += 1
            log.warning("%s skipped: robots.txt disallows %s", f.feed_id, f.url)
        except (requests.RequestException, ET.ParseError) as exc:
            row.outcome, row.error = "error", f"{type(exc).__name__}: {exc}"
            stats.errors += 1
            stats.error_messages.append(f"{f.feed_id} {f.publisher}: {exc}")
            log.error("%s failed: %s", f.feed_id, exc)
        store.add_fetch_log(row)
    return stats


def check_feed(fetcher: PoliteFetcher, feed: PlannedFeed, now: datetime | None = None) -> dict:
    """Probe one feed without storing anything: robots, HTTP status, parse, item count, newest date."""
    res = {"feed_id": feed.feed_id, "publisher": feed.publisher, "verdict": "OK", "detail": "",
           "items": 0, "newest": None}
    try:
        r = fetcher.get(feed.url)
    except RobotsDisallowed:
        return {**res, "verdict": "BLOCKED", "detail": "robots.txt disallows this URL - do not enable"}
    except requests.RequestException as exc:
        return {**res, "verdict": "FAIL", "detail": f"{type(exc).__name__}: {exc}"[:120]}
    if r.status != 200:
        return {**res, "verdict": "FAIL", "detail": f"HTTP {r.status} - URL wrong or moved"}
    try:
        items, _ = parse_publisher_feed(r.body, feed, 0, 10_000, now=now)
    except ET.ParseError:
        return {**res, "verdict": "FAIL", "detail": "not a valid RSS/Atom feed (maybe an HTML page)"}
    dated = [i.published_at for i in items if i.published_at]
    newest = max(dated) if dated else None
    res.update(items=len(items), newest=newest.date().isoformat() if newest else None)
    if not items:
        res.update(verdict="EMPTY", detail="valid feed but no items inside the lookback window")
    elif newest is None:
        res.update(verdict="CHECK", detail="items have no dates")
    elif (now or datetime.now(timezone.utc)).replace(tzinfo=None) - newest > timedelta(days=60):
        res.update(verdict="STALE", detail="newest item older than 60 days")
    return res


def is_feed_due(store: Store, feed: PlannedFeed, force: bool = False) -> bool:
    """True when the feed has not been fetched successfully within its cadence."""
    if force:
        return True
    last = store.last_ok(feed.feed_id)
    return last is None or datetime.now(timezone.utc).replace(tzinfo=None) - last >= timedelta(hours=feed.cadence_hours)
