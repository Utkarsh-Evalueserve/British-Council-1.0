"""Run report (pipeline step 10): what ran, what was found, what needs attention."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

import pandas as pd
from sqlalchemy import select

from src.loader.workbook import Workbook
from src.processing.dates import DateSelection
from src.storage.db import ArticleTag, FetchLog, PaidCall, RawArticle, Run, Store, utcnow
from .export import build_rows, counts_by_date

BAD_OUTCOMES = {"error", "http_error"}
NOT_USABLE = {"none", "robots_disallowed", "access_restricted"}


@dataclass
class Report:
    rows: list[tuple[str, str, object]] = field(default_factory=list)   # (section, metric, value)
    errors: pd.DataFrame = field(default_factory=pd.DataFrame)
    paid: pd.DataFrame = field(default_factory=pd.DataFrame)
    warnings: list[str] = field(default_factory=list)
    text: str = ""

    def frame(self) -> pd.DataFrame:
        return pd.DataFrame(self.rows, columns=["Section", "Metric", "Value"])


def start_of_today() -> datetime:
    return utcnow().replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)


def build_report(store: Store, wb: Workbook, window: DateSelection, since: datetime | None = None) -> Report:
    """Summarise runs started at/after ``since`` (UTC, default start of today) for the selected dates."""
    since = since or start_of_today()
    rep = Report()
    add = lambda sec, m, v: rep.rows.append((sec, m, v))  # noqa: E731
    cap = int(wb.runtime["MAX_PARALLEL_REQUESTS_PER_DAY"])
    names = dict(zip(wb["Company Master"]["Company ID"], wb["Company Master"]["Company / Organization"]))
    with store.session() as s:
        runs = s.scalars(select(Run).where(Run.started_at >= since)).all()
        coll_ids = [r.id for r in runs if r.kind in {"collect", "fallback"} and r.dates_label in (None, window.label())]
        add("Run", "Dates requested (publication date, UTC)", ", ".join(d.isoformat() for d in window.dates))
        add("Run", "Report period starts (UTC)", since.strftime("%Y-%m-%d %H:%M"))
        add("Run", "Runs in period", ", ".join(f"{r.kind or 'run'}#{r.id}" for r in runs) or "none")
        # ---- queries
        fl = s.scalars(select(FetchLog).where(FetchLog.run_id.in_(coll_ids))).all() if coll_ids else []
        by: dict[str, dict[str, int]] = {}
        for f in fl:
            st = f.source_type or ("publisher_rss" if f.feed_id else "unknown")
            d = by.setdefault(st, dict(attempted=0, ok=0, failed=0, blocked=0, restricted=0, unusable=0, found=0, new=0))
            d["attempted"] += 1
            d["ok"] += f.outcome == "ok"
            d["failed"] += f.outcome in BAD_OUTCOMES
            d["blocked"] += f.outcome == "robots_disallowed"
            d["restricted"] += f.outcome == "access_restricted"
            d["unusable"] += f.outcome == "none"
            d["found"] += f.items_found or 0
            d["new"] += f.items_new or 0
        add("Queries", "Free queries/sources attempted", sum(d["attempted"] for d in by.values()))
        for st, d in sorted(by.items()):
            add("Queries", f"  {st}",
                f"{d['attempted']} attempted: {d['ok']} ok, {d['failed']} failed, {d['blocked']} blocked by robots.txt, "
                f"{d['restricted']} access-restricted, {d['unusable']} nothing usable; found {d['found']}, new {d['new']}")
        dropped = 0
        for r in runs:
            if r.kind == "collect" and r.stats and r.id in coll_ids:
                dropped += int(json.loads(r.stats).get("outside_lookback", 0))
        add("Articles", "Items dropped (not on the selected dates, or undated)", dropped)
        # ---- articles
        arts = s.scalars(select(RawArticle).where(RawArticle.collected_at >= since)).all()
        free = sum(1 for a in arts if a.collection_method == "free")
        add("Articles", "New articles stored this period", f"{len(arts)} (free {free}, paid {len(arts) - free})")
        exact = sum(1 for a in arts if a.duplicate_of is not None)
        near = sum(1 for a in arts if a.duplicate_of is None and a.duplicate_cluster_id not in (None, a.id))
        unique = sum(1 for a in arts if a.duplicate_cluster_id == a.id)
        add("Articles", "Duplicates removed (exact URL / same publisher+title+day)", exact)
        add("Articles", "Duplicates removed (near-identical title)", near)
        add("Articles", "Unique articles", unique)
        add("Articles", "Syndicated copies linked to a story cluster (kept, source URL retained)",
            sum(1 for a in arts if a.story_cluster_id is not None))
        unprocessed = sum(1 for a in arts if a.processed_at is None)
        if unprocessed:
            rep.warnings.append(f"{unprocessed} stored articles are not processed yet: run --process before exporting.")
        ids = [a.id for a in arts]
        tags = s.scalars(select(ArticleTag).where(ArticleTag.article_id.in_(ids))).all() if ids else []
        add("Tagging", "Company tags accepted", sum(t.status == "accepted" for t in tags))
        add("Tagging", "Tags needing human review", sum(t.status == "needs_review" for t in tags))
        tagged = {t.article_id for t in tags if t.status == "accepted"}
        add("Tagging", "Articles with no accepted company tag", sum(1 for a in arts if a.id not in tagged and a.processed_at))
        # ---- paid
        calls = s.scalars(select(PaidCall).where(PaidCall.called_at >= since)).all()
        ok = [c for c in calls if c.status == "ok"]
        explicit = any((r.kind == "fallback" and "full web search" in (r.note or "")) for r in runs)
        add("Parallel.ai (paid)", "Enabled in Runtime Config",
            "Yes" if wb.runtime["PARALLEL_AI_ENABLED"] else
            ("No (used explicitly by --full for this run)" if explicit else "No"))
        add("Parallel.ai (paid)", "Calls this period", f"{len(calls)} ({len(ok)} ok, {len(calls) - len(ok)} failed)")
        add("Parallel.ai (paid)", "Results returned / new articles stored",
            f"{sum(c.result_count or 0 for c in calls)} / {sum(c.new_articles or 0 for c in calls)}")
        add("Parallel.ai (paid)", "Daily cap used today (UTC)", f"{store.paid_calls_today()} of {cap}")
        rep.paid = pd.DataFrame([{
            "Time (UTC)": c.called_at, "Company": names.get(c.company_id, c.company_id), "Config ID": c.config_id,
            "Reason": c.reason, "Mode": c.mode, "Status": c.status, "Results": c.result_count,
            "New articles": c.new_articles, "Query": c.query, "Error": c.error} for c in calls])
        # ---- errors
        err_rows = [{"Source": f.source_type or "feed", "ID": f.config_id or f.feed_id, "Company": names.get(f.company_id, ""),
                     "Outcome": f.outcome, "Detail": f.error, "URL": f.url}
                    for f in fl if f.outcome != "ok"]
        err_rows += [{"Source": "parallel_ai", "ID": c.config_id, "Company": names.get(c.company_id, ""),
                      "Outcome": "error", "Detail": c.error, "URL": ""} for c in calls if c.status == "error"]
        rep.errors = pd.DataFrame(err_rows)
        add("Errors", "Problems logged (failed / blocked / restricted / unusable)", len(err_rows))
        add("Errors", "  of which real failures", sum(1 for e in err_rows if e["Outcome"] in BAD_OUTCOMES))
    # ---- export view
    df = build_rows(store, wb, False, window)
    everything = build_rows(store, wb, True, window)
    hidden = int(everything["Company ID"].isna().sum()) if len(everything) else 0
    add("Export", "Rows in export (article x company)", len(df))
    add("Export", "Articles on these dates with NO company match (hidden; export with --include-untagged)", hidden)
    add("Export", "Rows flagged for review", int((df["Review Flag"] == "Yes").sum()) if len(df) else 0)
    per = counts_by_date(df, window)
    for d, c in per.items():
        add("Export", f"  rows published {d}", c)
        if c == 0:
            rep.warnings.append(f"No articles for {d}. Feeds only reach back days to weeks, so collect close to the date.")
    if len(df) == 0 and hidden:
        rep.warnings.append(f"{hidden} articles were published on these dates but none matched your monitored companies. "
                            "Run --export --include-untagged to see them (general education feeds rarely name specific companies).")
    oldest = min(window.dates)
    if (utcnow().date() - oldest).days > 3:
        rep.warnings.append(f"{oldest.isoformat()} is more than 3 days ago; feeds and newsrooms may no longer list its articles. "
                            "Collect close to the date for fuller results.")
    if by and all(d["ok"] == 0 for d in by.values()):
        rep.warnings.append("No free source succeeded in this period. Check the network and the errors sheet.")
    if sum(d["blocked"] for d in by.values()):
        rep.warnings.append("Some sources were blocked by robots.txt and were skipped (rule respected).")
    if wb.runtime["PARALLEL_AI_ENABLED"] and store.paid_calls_today() >= cap:
        rep.warnings.append(f"Daily Parallel.ai cap ({cap}) reached; later fallbacks were skipped.")
    rep.text = render_text(rep)
    return rep


def render_text(rep: Report) -> str:
    lines = ["RUN REPORT", "=" * 60]
    section = None
    for sec, metric, value in rep.rows:
        if sec != section:
            lines += ["", sec.upper()]
            section = sec
        lines.append(f"  {metric}: {value}")
    if len(rep.errors):
        lines += ["", "PROBLEMS (first 15)"]
        for _, e in rep.errors.head(15).iterrows():
            lines.append(f"  [{e['Outcome']}] {e['Source']} {e['ID']} {e['Company'] or ''} {e['Detail'] or ''}".rstrip())
    if rep.warnings:
        lines += ["", "ATTENTION"] + [f"  - {w}" for w in rep.warnings]
    return "\n".join(lines)
