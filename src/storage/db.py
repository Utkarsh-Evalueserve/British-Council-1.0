"""SQLite storage via SQLAlchemy 2.0 (portable to Postgres by changing the URL)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import json
import logging

from sqlalchemy import DateTime, func, inspect, text, delete, ForeignKey, Integer, String, Text, UniqueConstraint, create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column


log = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Run(Base):
    __tablename__ = "runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    note: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str | None] = mapped_column(String(20))          # collect | process | fallback | export
    dates_label: Mapped[str | None] = mapped_column(String(200))  # dates the user asked for
    stats: Mapped[str | None] = mapped_column(Text)               # JSON counters for the run report


class FetchLog(Base):
    """One row per attempted query: outcome is never silent."""
    __tablename__ = "fetch_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"))
    config_id: Mapped[str | None] = mapped_column(String(20), index=True)
    feed_id: Mapped[str | None] = mapped_column(String(20), index=True)
    company_id: Mapped[str | None] = mapped_column(String(20))
    geography_id: Mapped[str] = mapped_column(String(20))
    url: Mapped[str] = mapped_column(Text)
    source_type: Mapped[str | None] = mapped_column(String(30))
    outcome: Mapped[str] = mapped_column(String(30))  # ok | robots_disallowed | http_error | error
    http_status: Mapped[int | None] = mapped_column(Integer)
    items_found: Mapped[int] = mapped_column(Integer, default=0)
    items_new: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class RawArticle(Base):
    """Raw collected metadata (no article body). Tagged with the producing config or feed ID."""
    __tablename__ = "raw_articles"
    __table_args__ = (UniqueConstraint("source_key", "guid", name="uq_source_guid"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"))
    source_key: Mapped[str] = mapped_column(String(20), index=True)  # config_id or feed_id
    config_id: Mapped[str | None] = mapped_column(String(20), index=True)  # search config (query sources)
    feed_id: Mapped[str | None] = mapped_column(String(20), index=True)  # Publisher Feeds row
    company_id: Mapped[str | None] = mapped_column(String(20), index=True)  # NULL until tagged (Phase 3)
    geography_id: Mapped[str] = mapped_column(String(20))
    source_type: Mapped[str] = mapped_column(String(30))
    collection_method: Mapped[str] = mapped_column(String(10), default="free")
    guid: Mapped[str] = mapped_column(String(500))
    title: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    canonical_url: Mapped[str] = mapped_column(Text)
    source_name: Mapped[str | None] = mapped_column(String(300))
    publisher_domain: Mapped[str | None] = mapped_column(String(300), index=True)
    snippet: Mapped[str | None] = mapped_column(Text)
    verified_alias: Mapped[str | None] = mapped_column(Text)  # name found in a search result's excerpts
    published_at: Mapped[datetime | None] = mapped_column(DateTime)  # UTC
    query_language: Mapped[str | None] = mapped_column(String(20))
    # Phase 3 outputs (processing)
    duplicate_of: Mapped[int | None] = mapped_column(Integer)           # D-002/D-003 exact duplicate root
    duplicate_cluster_id: Mapped[int | None] = mapped_column(Integer, index=True)  # root id; == id for roots
    story_cluster_id: Mapped[int | None] = mapped_column(Integer, index=True)      # D-006 syndication
    dedup_rule: Mapped[str | None] = mapped_column(String(10))
    publisher_country: Mapped[str | None] = mapped_column(String(20))   # G-001 origin signal
    processed_at: Mapped[datetime | None] = mapped_column(DateTime)
    collected_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ArticleTag(Base):
    """Company attribution for a raw article (T-001..T-004). One row per article x company."""
    __tablename__ = "article_tags"
    id: Mapped[int] = mapped_column(primary_key=True)
    article_id: Mapped[int] = mapped_column(ForeignKey("raw_articles.id"), index=True)
    company_id: Mapped[str] = mapped_column(String(20), index=True)
    matched_alias: Mapped[str] = mapped_column(Text)
    entity_type: Mapped[str] = mapped_column(String(100))
    relationship_type: Mapped[str] = mapped_column(String(40))
    matched_in: Mapped[str] = mapped_column(String(10))
    confidence: Mapped[float] = mapped_column()
    status: Mapped[str] = mapped_column(String(15))          # accepted | needs_review
    review_flag: Mapped[bool] = mapped_column(default=False)
    reasons: Mapped[str | None] = mapped_column(Text)
    local_name_id: Mapped[str | None] = mapped_column(String(20))
    also_matched: Mapped[str | None] = mapped_column(Text)


class RejectedMatch(Base):
    """T-005: suppressed matches with a reason code for QA."""
    __tablename__ = "rejected_matches"
    id: Mapped[int] = mapped_column(primary_key=True)
    article_id: Mapped[int] = mapped_column(ForeignKey("raw_articles.id"), index=True)
    company_id: Mapped[str] = mapped_column(String(20))
    alias: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)


class ArticleGeo(Base):
    """G-002 geography tags (multi-country allowed)."""
    __tablename__ = "article_geo"
    id: Mapped[int] = mapped_column(primary_key=True)
    article_id: Mapped[int] = mapped_column(ForeignKey("raw_articles.id"), index=True)
    geography_id: Mapped[str] = mapped_column(String(20), index=True)
    confidence: Mapped[float] = mapped_column()
    signals: Mapped[str | None] = mapped_column(Text)


class SiteStrategy(Base):
    """Discovered way to follow an official site (cached so discovery is not repeated every run)."""
    __tablename__ = "site_strategies"
    config_id: Mapped[str] = mapped_column(String(20), primary_key=True)
    kind: Mapped[str] = mapped_column(String(15))  # rss | sitemap | page | none | blocked | restricted | error
    endpoint: Mapped[str | None] = mapped_column(Text)
    page_url: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(String(20))
    notes: Mapped[str | None] = mapped_column(Text)
    discovered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    fail_count: Mapped[int] = mapped_column(Integer, default=0)


class PaidCall(Base):
    """Every Parallel.ai call (or reserved attempt). Counts toward the daily cap, successes and failures alike."""
    __tablename__ = "paid_calls"
    id: Mapped[int] = mapped_column(primary_key=True)
    called_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    day_utc: Mapped[str] = mapped_column(String(10), index=True)
    run_id: Mapped[int | None] = mapped_column(Integer)
    config_id: Mapped[str] = mapped_column(String(20))
    company_id: Mapped[str] = mapped_column(String(20))
    monitoring_group: Mapped[str] = mapped_column(String(300))
    query: Mapped[str] = mapped_column(Text)               # search_queries + objective as sent
    reason: Mapped[str] = mapped_column(Text)              # which fallback trigger(s) fired
    mode: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(15), default="pending")  # pending | ok | error
    http_status: Mapped[int | None] = mapped_column(Integer)
    result_count: Mapped[int] = mapped_column(Integer, default=0)
    new_articles: Mapped[int] = mapped_column(Integer, default=0)
    search_id: Mapped[str | None] = mapped_column(String(100))
    usage: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)


class Store:
    """Thin repository around a SQLAlchemy engine."""

    def __init__(self, url: str) -> None:
        if url.startswith("sqlite:///") and url != "sqlite:///:memory:":
            Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(url)
        Base.metadata.create_all(self.engine)
        self._migrate()

    def _migrate(self) -> None:
        """Add columns introduced by newer versions to an existing database (SQLite ALTER TABLE).

        Never drops or rewrites data. New columns are added as nullable.
        """
        insp = inspect(self.engine)
        with self.engine.begin() as conn:
            for table in Base.metadata.sorted_tables:
                have = {c["name"] for c in insp.get_columns(table.name)}
                for col in table.columns:
                    if col.name not in have:
                        ddl = col.type.compile(self.engine.dialect)
                        conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN "{col.name}" {ddl}'))
                        log.info("Database upgraded: added %s.%s", table.name, col.name)

    def session(self) -> Session:
        return Session(self.engine)

    def start_run(self, note: str | None = None, kind: str | None = None,
                  dates_label: str | None = None) -> int:
        with self.session() as s:
            run = Run(note=note, kind=kind, dates_label=dates_label)
            s.add(run)
            s.commit()
            return run.id

    def finish_run(self, run_id: int, stats: dict | None = None) -> None:
        with self.session() as s:
            run = s.get(Run, run_id)
            run.finished_at = utcnow()
            if stats is not None:
                run.stats = json.dumps(stats, default=str)
            s.commit()

    def add_articles(self, items: list[RawArticle]) -> int:
        """Insert, skipping rows already stored for the same (config_id, guid). Returns new count."""
        new = 0
        with self.session() as s:
            for it in items:
                exists = s.scalar(select(RawArticle.id).where(
                    RawArticle.source_key == it.source_key, RawArticle.guid == it.guid))
                if exists is None:
                    s.add(it)
                    new += 1
            s.commit()
        return new

    def add_fetch_log(self, row: FetchLog) -> None:
        with self.session() as s:
            s.add(row)
            s.commit()

    def get_strategy(self, config_id: str) -> SiteStrategy | None:
        with self.session() as s:
            row = s.get(SiteStrategy, config_id)
            if row is not None:
                s.expunge(row)
            return row

    def save_strategy(self, row: SiteStrategy) -> None:
        with self.session() as s:
            s.merge(row)
            s.commit()

    def known_urls(self, source_key: str) -> set[str]:
        """Canonical URLs already stored for a config/feed (new-item detection)."""
        with self.session() as s:
            return set(s.scalars(select(RawArticle.canonical_url).where(RawArticle.source_key == source_key)))

    def last_ok(self, key: str) -> datetime | None:
        """Time of the last successful fetch for a config or feed ID."""
        with self.session() as s:
            return s.scalar(select(func.max(FetchLog.fetched_at)).where(
                FetchLog.outcome == "ok", (FetchLog.config_id == key) | (FetchLog.feed_id == key)))

    def paid_calls_today(self, day: str | None = None) -> int:
        """Calls reserved or made today (UTC), including failures: the number the daily cap compares to."""
        day = day or utcnow().strftime("%Y-%m-%d")
        with self.session() as s:
            return s.scalar(select(func.count(PaidCall.id)).where(PaidCall.day_utc == day)) or 0

    def reserve_paid_call(self, **fields) -> int:
        """Write the call row BEFORE calling the API so a crash can never under-count the cap."""
        with self.session() as s:
            row = PaidCall(day_utc=utcnow().strftime("%Y-%m-%d"), **fields)
            s.add(row)
            s.commit()
            return row.id

    def finish_paid_call(self, call_id: int, **fields) -> PaidCall:
        with self.session() as s:
            row = s.get(PaidCall, call_id)
            for k, v in fields.items():
                setattr(row, k, v)
            s.commit()
            s.refresh(row)
            s.expunge(row)
            return row

    def purge_older_than(self, days: int, dry_run: bool = True) -> dict[str, int]:
        """Delete articles (and their tags/geo/rejections) first collected more than ``days`` ago."""
        cutoff = utcnow().replace(tzinfo=None) - timedelta(days=days)
        with self.session() as s:
            ids = list(s.scalars(select(RawArticle.id).where(RawArticle.collected_at < cutoff)))
            out = {"articles": len(ids), "tags": 0, "geo": 0, "rejected": 0}
            if ids and not dry_run:
                out["tags"] = s.execute(delete(ArticleTag).where(ArticleTag.article_id.in_(ids))).rowcount
                out["geo"] = s.execute(delete(ArticleGeo).where(ArticleGeo.article_id.in_(ids))).rowcount
                out["rejected"] = s.execute(delete(RejectedMatch).where(RejectedMatch.article_id.in_(ids))).rowcount
                s.execute(delete(RawArticle).where(RawArticle.id.in_(ids)))
                s.commit()
            return out
