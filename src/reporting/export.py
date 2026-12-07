"""Interim export of processed articles to Excel/CSV (full run report arrives in Phase 6)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from sqlalchemy import select

from src.loader.workbook import Workbook
from src.storage.db import ArticleGeo, ArticleTag, RawArticle, Store

COLUMNS = ["Article Title", "URL", "Source", "Published (UTC)", "Language", "Monitoring Group",
           "Company ID", "Matched Alias", "Entity Type", "Country", "Confidence", "Review Flag",
           "Review Reason", "Collection Method", "Source Type", "Copies Merged", "Story Cluster"]


def build_rows(store: Store, wb: Workbook, include_untagged: bool = False, window=None) -> pd.DataFrame:
    """One row per (unique article x company). Duplicates are merged into their cluster root."""
    names = dict(zip(wb["Company Master"]["Company ID"], wb["Company Master"]["Company / Organization"]))
    geo_names = dict(zip(wb["Country-Language Master"]["Geography ID"],
                         wb["Country-Language Master"]["Normalized Geography"]))
    rows: list[dict] = []
    with store.session() as s:
        arts = s.scalars(select(RawArticle).where(RawArticle.processed_at.is_not(None))).all()
        members: dict[int, list[RawArticle]] = {}
        for a in arts:
            members.setdefault(a.duplicate_cluster_id or a.id, []).append(a)
        tags: dict[int, list[ArticleTag]] = {}
        for t in s.scalars(select(ArticleTag)):
            tags.setdefault(t.article_id, []).append(t)
        geos: dict[int, list[ArticleGeo]] = {}
        for g in s.scalars(select(ArticleGeo)):
            geos.setdefault(g.article_id, []).append(g)
        for root_id, group in members.items():
            root = next((a for a in group if a.id == root_id), group[0])
            if window is not None and not window.contains(root.published_at.replace(tzinfo=timezone.utc)
                                                          if root.published_at else None):
                continue  # exact-date mode: undated or other-date articles are not exported
            best: dict[str, ArticleTag] = {}
            for a in group:
                for t in tags.get(a.id, []):
                    cur = best.get(t.company_id)
                    if cur is None or (t.status == "accepted", t.confidence) > (cur.status == "accepted", cur.confidence):
                        best[t.company_id] = t
            country = "; ".join(sorted({geo_names.get(g.geography_id, g.geography_id)
                                        for a in group for g in geos.get(a.id, [])}))
            base = {
                "Article Title": root.title, "URL": root.url, "Source": root.source_name or root.publisher_domain,
                "Published (UTC)": root.published_at, "Language": root.query_language, "Country": country,
                "Collection Method": root.collection_method, "Source Type": root.source_type,
                "Copies Merged": len(group), "Story Cluster": root.story_cluster_id,
            }
            for cid, t in sorted(best.items(), key=lambda kv: -kv[1].confidence):
                rows.append({**base, "Monitoring Group": names.get(cid, cid), "Company ID": cid,
                             "Matched Alias": t.matched_alias, "Entity Type": t.entity_type,
                             "Confidence": t.confidence,
                             "Review Flag": "Yes" if (t.review_flag or t.status != "accepted") else "No",
                             "Review Reason": t.reasons})
            if not best and include_untagged:
                rows.append({**base, "Monitoring Group": None, "Company ID": None, "Matched Alias": None,
                             "Entity Type": None, "Confidence": None, "Review Flag": None, "Review Reason": None})
    df = pd.DataFrame(rows, columns=COLUMNS)
    return df.sort_values(["Review Flag", "Published (UTC)"], ascending=[True, False], na_position="last") if len(df) else df


README_ROWS = [
    ("Articles", "One row per unique article and company. Duplicates are merged ('Copies Merged' says how many)."),
    ("Unmatched", "Articles published on your dates that matched NO monitored company (for checking, not for reporting)."),
    ("Review Flag", "Yes = a person should check the match (ambiguous name, shared alias, parent mention, low confidence)."),
    ("Review Reason", "Why it was flagged, e.g. ambiguous_alias_no_context, alias_shared_with:CAP-xxx, source_manual_review."),
    ("Confidence", "1.0 exact unambiguous match in the title; lower when matched in the snippet, ambiguous or indirect."),
    ("Matched Alias / Entity Type", "The name found and what it is (product, subsidiary, local name, official source ...)."),
    ("Collection Method", "free = RSS / company site; paid = Parallel.ai fallback."),
    ("Country", "Countries with explicit evidence in the article (name in title, or two supporting signals)."),
    ("Language", "Language of the feed/search that produced the article (not detected from the text)."),
    ("Dates", "Published date in UTC. Only the dates you requested are included."),
]


def _style(ws, widths: dict[str, int], review_col: str | None = None) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill
    head = PatternFill("solid", fgColor="1F3864")
    for c in ws[1]:
        c.font, c.fill = Font(bold=True, color="FFFFFF"), head
        c.alignment = Alignment(vertical="center", wrap_text=True)
    ws.freeze_panes = "A2"
    if ws.max_row > 1:
        ws.auto_filter.ref = ws.dimensions
    for i, c in enumerate(ws[1], 1):
        ws.column_dimensions[c.column_letter].width = widths.get(str(c.value), 18)
    if review_col:
        idx = next((i for i, c in enumerate(ws[1], 1) if c.value == review_col), None)
        if idx:
            amber = PatternFill("solid", fgColor="FFE699")
            for row in ws.iter_rows(min_row=2):
                if row[idx - 1].value == "Yes":
                    for c in row:
                        c.fill = amber
    for row in ws.iter_rows(min_row=2):
        for c in row:
            if hasattr(c.value, "year") and c.number_format == "General":
                c.number_format = "yyyy-mm-dd hh:mm"


def export(store: Store, wb: Workbook, out_dir: str | Path = "output", include_untagged: bool = False,
           window=None, report=None) -> tuple[Path, Path, int]:
    """Write CSV (UTF-8 with BOM, Articles only) and a formatted XLSX.

    The workbook has sheets: Articles, Review Queue, Run Report, Problems, Paid Calls, Read Me.
    Returns (csv_path, xlsx_path, article_row_count).
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    df = build_rows(store, wb, include_untagged, window)
    name = f"news_{window.label()}" if window is not None else f"news_{stamp}"
    csv_path, xlsx_path = out / f"{name}.csv", out / f"{name}.xlsx"
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")
    flagged = df[df["Review Flag"] == "Yes"] if len(df) else df
    everything = build_rows(store, wb, True, window)
    unmatched = everything[everything["Company ID"].isna()] if len(everything) else everything
    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as w:
        df.to_excel(w, index=False, sheet_name="Articles")
        flagged.to_excel(w, index=False, sheet_name="Review Queue")
        unmatched.drop(columns=["Monitoring Group", "Company ID", "Matched Alias", "Entity Type", "Confidence",
                                "Review Flag", "Review Reason"], errors="ignore").to_excel(
            w, index=False, sheet_name="Unmatched")
        if report is not None:
            report.frame().to_excel(w, index=False, sheet_name="Run Report")
            (report.errors if len(report.errors) else pd.DataFrame(columns=["Source", "ID", "Company", "Outcome", "Detail", "URL"])
             ).to_excel(w, index=False, sheet_name="Problems")
            (report.paid if len(report.paid) else pd.DataFrame(columns=["Time (UTC)", "Company", "Reason", "Status"])
             ).to_excel(w, index=False, sheet_name="Paid Calls")
        pd.DataFrame(README_ROWS, columns=["Topic", "Meaning"]).to_excel(w, index=False, sheet_name="Read Me")
        widths = {"Article Title": 60, "URL": 45, "Source": 24, "Published (UTC)": 18, "Monitoring Group": 28,
                  "Matched Alias": 24, "Entity Type": 24, "Country": 20, "Review Reason": 40, "Query": 60,
                  "Detail": 50, "Metric": 70, "Value": 70, "Meaning": 100, "Topic": 28, "Section": 20}
        for ws in w.book.worksheets:
            _style(ws, widths, "Review Flag" if ws.title in {"Articles", "Review Queue"} else None)
    return csv_path, xlsx_path, len(df)


def counts_by_date(df: pd.DataFrame, window) -> dict[str, int]:
    """Exported rows per selected date (zeros included, so empty days are visible)."""
    got = df["Published (UTC)"].dropna().dt.date.value_counts().to_dict() if len(df) else {}
    return {d.isoformat(): int(got.get(d, 0)) for d in window.dates}
