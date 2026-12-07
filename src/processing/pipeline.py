"""Process stored raw articles: tag entities, geo-tag, deduplicate, write results."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import delete, select

from src.storage.db import ArticleGeo, ArticleTag, RawArticle, RejectedMatch, Store, utcnow
from .dedup import DedupRecord, deduplicate
from .entity_tagger import EntityTagger
from .geo_tagger import GeoTagger

log = logging.getLogger(__name__)


@dataclass
class ProcessStats:
    articles_processed: int = 0
    articles_tagged: int = 0
    tags_accepted: int = 0
    tags_needs_review: int = 0
    matches_rejected: int = 0
    geo_tags: int = 0
    exact_duplicates: int = 0
    near_duplicates: int = 0
    syndicated_in_story_clusters: int = 0
    unique_articles: int = 0


def process_articles(store: Store, tagger: EntityTagger, geo: GeoTagger,
                     fuzzy_threshold: float = 0.92, window_days: int = 14) -> ProcessStats:
    """Tag + geo-tag new articles, then recompute dedup over the recent window.

    Tags are stored per raw record; a story reported by several sources is stored once
    as a cluster root and its duplicates point to it, so export can union tags per cluster.
    """
    stats = ProcessStats()
    with store.session() as s:
        new = s.scalars(select(RawArticle).where(RawArticle.processed_at.is_(None))).all()
        for a in new:
            out = tagger.tag(a.title, a.snippet, a.publisher_domain)
            for m in out.matches:
                s.add(ArticleTag(
                    article_id=a.id, company_id=m.company_id, matched_alias=m.matched_alias,
                    entity_type=m.entity_type, relationship_type=m.relationship_type,
                    matched_in=m.matched_in, confidence=m.confidence, status=m.status,
                    review_flag=m.review_flag, reasons="; ".join(m.reasons) or None,
                    local_name_id=m.local_name_id, also_matched="; ".join(m.also_matched) or None))
                stats.tags_accepted += m.status == "accepted"
                stats.tags_needs_review += m.status == "needs_review"
            if a.source_type in ("official_site", "parallel_ai_fallback") and a.company_id and \
                    all(m.company_id != a.company_id for m in out.matches):
                official = a.source_type == "official_site"     # own site = certain; search = verified mention
                s.add(ArticleTag(
                    article_id=a.id, company_id=a.company_id, matched_alias=a.verified_alias or a.source_name or a.publisher_domain or "",
                    entity_type="Official source" if official else "Web search (verified mention)",
                    relationship_type="OFFICIAL_SOURCE" if official else "SEARCH_VERIFIED", matched_in="source",
                    confidence=1.0 if official else 0.9, status="accepted", review_flag=False,
                    reasons="official_site_source" if official else "search_result_mentions_company"))
                stats.tags_accepted += 1
                stats.articles_tagged += not out.matches
            for r in out.rejected:
                s.add(RejectedMatch(article_id=a.id, company_id=r.company_id, alias=r.alias, reason=r.reason))
            stats.matches_rejected += len(out.rejected)
            stats.articles_tagged += bool(out.matches)
            g = geo.tag(a.title, a.snippet, a.publisher_domain,
                        a.geography_id if a.source_type == "publisher_rss" or a.geography_id else None)
            a.publisher_country = g.publisher_country
            for t in g.tags:
                s.add(ArticleGeo(article_id=a.id, geography_id=t.geography_id,
                                 confidence=t.confidence, signals="; ".join(t.signals)))
            stats.geo_tags += len(g.tags)
            a.processed_at = utcnow()
            stats.articles_processed += 1
        s.flush()

        cutoff = utcnow().replace(tzinfo=None) - timedelta(days=window_days)
        rows = s.scalars(select(RawArticle).where(RawArticle.collected_at >= cutoff)).all()
        tags = {}
        for t in s.execute(select(ArticleTag.article_id, ArticleTag.company_id)
                           .where(ArticleTag.status == "accepted")):
            tags.setdefault(t[0], set()).add(t[1])
        recs = {r.id: DedupRecord(
            id=r.id, canonical_url=r.canonical_url, title=r.title,
            publisher_domain=r.publisher_domain, published_at=r.published_at,
            first_seen=r.collected_at, language=r.query_language, snippet=r.snippet,
            company_ids=frozenset(tags.get(r.id, ()))) for r in rows}
        deduplicate(list(recs.values()), fuzzy_threshold)
        for r in rows:
            d = recs[r.id]
            r.duplicate_of, r.duplicate_cluster_id = d.duplicate_of, d.duplicate_cluster_id
            r.story_cluster_id, r.dedup_rule = d.story_cluster_id, d.rule
        stats.exact_duplicates = sum(1 for d in recs.values() if d.duplicate_of is not None)
        stats.near_duplicates = sum(1 for d in recs.values()
                                    if d.duplicate_of is None and d.duplicate_cluster_id != d.id)
        stats.unique_articles = sum(1 for d in recs.values() if d.duplicate_cluster_id == d.id)
        stats.syndicated_in_story_clusters = sum(1 for d in recs.values() if d.story_cluster_id)
        s.commit()
    return stats


def cluster_tags(store: Store, cluster_id: int) -> dict[str, float]:
    """Union of accepted company tags across a duplicate cluster (company_id -> best confidence)."""
    with store.session() as s:
        ids = s.scalars(select(RawArticle.id).where(RawArticle.duplicate_cluster_id == cluster_id)).all()
        best: dict[str, float] = {}
        for t in s.scalars(select(ArticleTag).where(ArticleTag.article_id.in_(ids),
                                                    ArticleTag.status == "accepted")):
            best[t.company_id] = max(best.get(t.company_id, 0), t.confidence)
        return best
