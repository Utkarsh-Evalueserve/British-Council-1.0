"""Run the sample articles through the real pipeline (in-memory DB) for review and tests."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from src.loader.workbook import Workbook
from src.storage.db import ArticleGeo, ArticleTag, RawArticle, Store
from .entity_tagger import EntityTagger
from .geo_tagger import GeoTagger
from .normalise import canonicalize_url, domain_of
from .pipeline import ProcessStats, process_articles

SAMPLE_PATH = Path("samples/sample_articles.csv")


def load_samples(path: Path = SAMPLE_PATH) -> list[dict]:
    with Path(path).open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def run_samples(wb: Workbook, path: Path = SAMPLE_PATH) -> tuple[Store, dict[str, int], ProcessStats]:
    """Insert samples (in file order = first-seen order), process, return store + id map."""
    store = Store("sqlite:///:memory:")
    run = store.start_run("samples")
    base = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    ids: dict[str, int] = {}
    with store.session() as s:
        for i, r in enumerate(load_samples(path)):
            a = RawArticle(
                run_id=run, source_key="SAMPLE", feed_id="SAMPLE", config_id=None, company_id=None,
                geography_id=r["feed_geography_id"], source_type="publisher_rss", guid=r["sample_id"],
                title=r["title"], url=r["url"], canonical_url=canonicalize_url(r["url"]),
                source_name=r["publisher_domain"], publisher_domain=domain_of(f"https://{r['publisher_domain']}"),
                snippet=r["snippet"] or None, published_at=datetime.fromisoformat(r["published_at"]),
                query_language=r["language"], collected_at=base + timedelta(seconds=i))
            s.add(a)
            s.flush()
            ids[r["sample_id"]] = a.id
        s.commit()
    stats = process_articles(store, EntityTagger(wb), GeoTagger(wb),
                             fuzzy_threshold=wb.runtime["FUZZY_TITLE_THRESHOLD"])
    return store, ids, stats


def describe(store: Store, ids: dict[str, int]) -> list[dict]:
    """Per-sample outcome rows (tags, geo, dedup) for printing/assertions."""
    rev = {v: k for k, v in ids.items()}
    out = []
    with store.session() as s:
        for sid, aid in ids.items():
            a = s.get(RawArticle, aid)
            tags = s.scalars(select(ArticleTag).where(ArticleTag.article_id == aid)).all()
            geos = s.scalars(select(ArticleGeo).where(ArticleGeo.article_id == aid)).all()
            out.append({
                "sample_id": sid, "title": a.title,
                "accepted": sorted(t.company_id for t in tags if t.status == "accepted"),
                "review": sorted(t.company_id for t in tags if t.status == "needs_review"),
                "tags": [(t.company_id, t.matched_alias, t.entity_type, t.confidence, t.reasons) for t in tags],
                "geo": sorted(g.geography_id for g in geos),
                "duplicate_of": rev.get(a.duplicate_of), "cluster": rev.get(a.duplicate_cluster_id),
                "story": a.story_cluster_id and rev.get(a.story_cluster_id) , "rule": a.dedup_rule,
            })
    return out
