"""SQLite storage via SQLAlchemy 2.0 (portable to Postgres by changing the URL)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column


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
    published_at: Mapped[datetime | None] = mapped_column(DateTime)  # UTC
    query_language: Mapped[str | None] = mapped_column(String(20))
    collected_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Store:
    """Thin repository around a SQLAlchemy engine."""

    def __init__(self, url: str) -> None:
        if url.startswith("sqlite:///") and url != "sqlite:///:memory:":
            Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(url)
        Base.metadata.create_all(self.engine)

    def session(self) -> Session:
        return Session(self.engine)

    def start_run(self, note: str | None = None) -> int:
        with self.session() as s:
            run = Run(note=note)
            s.add(run)
            s.commit()
            return run.id

    def finish_run(self, run_id: int) -> None:
        with self.session() as s:
            s.get(Run, run_id).finished_at = utcnow()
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
