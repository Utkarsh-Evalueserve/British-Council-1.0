"""Google News RSS collector (free source). Stores metadata only."""
from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import requests

from src.planning.planner import PlannedQuery
from src.processing.normalise import (canonicalize_url, domain_of, parse_pub_date,
                                      split_title_source, strip_html)
from src.storage.db import FetchLog, RawArticle, Store
from .http import PoliteFetcher, RobotsDisallowed
from .xmlutil import parse_xml

log = logging.getLogger(__name__)


@dataclass
class CollectStats:
    """Counters for the run report."""
    queries_attempted: int = 0
    queries_ok: int = 0
    articles_found: int = 0
    articles_new: int = 0
    outside_lookback: int = 0
    robots_blocked: int = 0
    errors: int = 0
    error_messages: list[str] = field(default_factory=list)


def parse_feed(xml_bytes: bytes, q: PlannedQuery, run_id: int, max_results: int,
               now: datetime | None = None, window=None) -> tuple[list[RawArticle], int]:
    """Parse RSS into RawArticle rows, applying the lookback window and result cap.

    Returns (articles, number_dropped_outside_lookback). The RSS description holds only
    the title and publisher, so snippet is left empty rather than inventing text.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=q.lookback_days)
    root = parse_xml(xml_bytes)
    out: list[RawArticle] = []
    dropped = 0
    for item in root.iter("item"):
        if len(out) >= max_results:
            break
        link = (item.findtext("link") or "").strip()
        raw_title = (item.findtext("title") or "").strip()
        if not link or not raw_title:
            continue
        src_el = item.find("source")
        source_name = (src_el.text or "").strip() if src_el is not None else None
        source_url = src_el.get("url") if src_el is not None else None
        published = parse_pub_date(item.findtext("pubDate"), now=now)
        if window is not None:
            if not window.contains(published):
                dropped += 1
                continue
        elif published is not None and published < cutoff:
            dropped += 1
            continue
        guid = (item.findtext("guid") or link).strip()
        out.append(RawArticle(
            run_id=run_id, source_key=q.config_id, config_id=q.config_id, company_id=q.company_id,
            geography_id=q.geography_id, source_type=q.source_type, collection_method="free",
            guid=guid, title=split_title_source(strip_html(raw_title), source_name),
            url=link, canonical_url=canonicalize_url(link), source_name=source_name,
            publisher_domain=domain_of(source_url), snippet=None,
            published_at=published.replace(tzinfo=None) if published else None,
            query_language=q.language,
        ))
    return out, dropped


def collect_google_news(queries: list[PlannedQuery], fetcher: PoliteFetcher, store: Store,
                        run_id: int, default_max_results: int, window=None) -> CollectStats:
    """Run each google_news_rss query, store results and log every outcome."""
    stats = CollectStats()
    for q in queries:
        if q.source_type != "google_news_rss" or not q.url:
            continue
        stats.queries_attempted += 1
        row = FetchLog(run_id=run_id, config_id=q.config_id, company_id=q.company_id,
                       geography_id=q.geography_id, url=q.url, outcome="ok",
                       source_type="google_news_rss")
        try:
            res = fetcher.get(q.url)
            row.http_status = res.status
            if res.status != 200:
                row.outcome, row.error = "http_error", f"HTTP {res.status}"
                stats.errors += 1
                stats.error_messages.append(f"{q.config_id}: HTTP {res.status}")
            else:
                items, dropped = parse_feed(res.body, q, run_id, min(q.max_results, default_max_results), window=window)
                row.items_found = len(items)
                row.items_new = store.add_articles(items)
                stats.queries_ok += 1
                stats.articles_found += len(items)
                stats.articles_new += row.items_new
                stats.outside_lookback += dropped
        except RobotsDisallowed:
            row.outcome, row.error = "robots_disallowed", "robots.txt disallows this URL"
            stats.robots_blocked += 1
            log.warning("%s skipped: robots.txt disallows %s", q.config_id, q.url)
        except (requests.RequestException, ET.ParseError) as exc:
            row.outcome, row.error = "error", f"{type(exc).__name__}: {exc}"
            stats.errors += 1
            stats.error_messages.append(f"{q.config_id}: {exc}")
            log.error("%s failed: %s", q.config_id, exc)
        store.add_fetch_log(row)
    return stats
