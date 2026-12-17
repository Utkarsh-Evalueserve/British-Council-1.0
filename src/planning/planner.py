"""Build the run plan from enabled Search Configuration rows. No network access."""
from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from src.loader.workbook import Workbook

PRIORITY_ORDER = {"High": 0, "Medium": 1, "Low": 2}


@dataclass(frozen=True)
class PlannedQuery:
    """One executable search configuration."""

    config_id: str
    company_id: str
    monitoring_group: str
    geography_id: str
    geography: str
    source_type: str
    priority: str
    cadence_hours: int
    lookback_days: int
    max_results: int
    query: str | None
    url: str | None
    language: str | None


@dataclass(frozen=True)
class PlannedFeed:
    """One enabled row of the Publisher Feeds tab."""

    feed_id: str
    publisher: str
    url: str
    geography_id: str
    language: str | None
    priority: str
    cadence_hours: int
    lookback_days: int
    max_results: int


@dataclass
class Plan:
    """Ordered run list plus the paid-call estimate."""

    queries: list[PlannedQuery]
    parallel_enabled: bool
    parallel_daily_cap: int
    parallel_calls_estimate: int
    skipped_disabled_sources: dict[str, int]
    feeds: list[PlannedFeed] = field(default_factory=list)
    fallback: list[PlannedQuery] = field(default_factory=list)   # enabled parallel_ai_fallback rows


def _csv(value: str | None) -> set[str]:
    return {v.strip() for v in value.split(",") if v.strip()} if value else set()


def build_plan(wb: Workbook, groups: str | None = None, countries: str | None = None) -> Plan:
    """Select enabled rows (optionally a subset) ordered by priority, cadence, config ID.

    ``groups``: comma-separated Company IDs or exact group names.
    ``countries``: comma-separated Geography IDs, ISO codes or normalized names.
    A subset filter keeps the Global (GEO-001) rows for the chosen groups only
    if GEO-001 is listed explicitly; otherwise only the listed countries run.
    Row-level cadence/lookback win over Runtime Config defaults (agreed).
    """
    rt = wb.runtime
    sc = wb["Search Configuration"].copy()
    cm = wb["Company Master"]
    cl = wb["Country-Language Master"].set_index("Geography ID")

    active = set(cm.loc[cm["Active?"] == "Yes", "Company ID"])
    sc = sc[(sc["Enabled by Default?"] == "Yes") & sc["Company ID"].isin(active)]

    source_on = {
        "official_site": rt["OFFICIAL_SITE_ENABLED"],
        "parallel_ai_fallback": rt["PARALLEL_AI_ENABLED"],
    }
    skipped = {s: int((sc["Source Type"] == s).sum()) for s, on in source_on.items() if not on}
    # Google News RSS was removed: any leftover google_news_rss rows in the workbook are ignored.
    sc = sc[sc["Source Type"].map(source_on).fillna(False).astype(bool)]
    # Parallel rows are fallback-only: never part of the free-first run list.
    par = sc[sc["Source Type"] == "parallel_ai_fallback"]
    sc = sc[sc["Source Type"] != "parallel_ai_fallback"]

    g = _csv(groups)
    c = _csv(countries)
    ids: set[str] = set()
    if c:
        ids = set(cl.index[cl.index.isin(c) | cl["ISO / Market Code"].isin(c)
                           | cl["Normalized Geography"].isin(c)])
    if g:
        names = cm[cm["Company / Organization"].isin(g)]["Company ID"]
        keep = g | set(names)
        sc, par = sc[sc["Company ID"].isin(keep)], par[par["Company ID"].isin(keep)]
    if c:
        sc, par = sc[sc["Geography ID"].isin(ids)], par[par["Geography ID"].isin(ids)]

    sc = sc.assign(
        _p=sc["Priority"].map(PRIORITY_ORDER),
        _cad=pd.to_numeric(sc["Cadence Hours"]),
    ).sort_values(["_p", "_cad", "Config ID"])

    def nz(v: object) -> str | None:
        return None if pd.isna(v) else str(v)

    def to_queries(df: pd.DataFrame) -> list[PlannedQuery]:
        return [
        PlannedQuery(
            config_id=r["Config ID"], company_id=r["Company ID"],
            monitoring_group=r["Monitoring Group"], geography_id=r["Geography ID"],
            geography=cl.at[r["Geography ID"], "Normalized Geography"],
            source_type=r["Source Type"], priority=r["Priority"],
            cadence_hours=int(r["_cad"]), lookback_days=int(r["Lookback Days"]),
            max_results=int(r["Max Results"]), query=nz(r["Search Query"]),
            url=nz(r["Source URL / Endpoint"]), language=nz(r["Query Language Code"]),
        )
        for _, r in df.iterrows()
        ]

    queries = to_queries(sc)
    par = par.assign(_p=par["Priority"].map(PRIORITY_ORDER),
                     _cad=pd.to_numeric(par["Cadence Hours"])).sort_values(["_p", "_cad", "Config ID"])
    fallback = to_queries(par)
    feeds: list[PlannedFeed] = []
    if "Publisher Feeds" in wb.sheets:
        pf = wb["Publisher Feeds"]
        pf = pf[pf["Enabled by Default?"] == "Yes"]
        if c:
            pf = pf[pf["Geography ID"].isin(ids)]
        pf = pf.assign(_p=pf["Priority"].map(PRIORITY_ORDER),
                       _cad=pd.to_numeric(pf["Cadence Hours"])).sort_values(["_p", "_cad", "Feed ID"])
        feeds = [
            PlannedFeed(r["Feed ID"], r["Publisher"], r["Feed URL"], r["Geography ID"],
                        nz(r["Language BCP-47"]), r["Priority"], int(r["_cad"]),
                        int(r["Lookback Days"]), int(r["Max Results"]))
            for _, r in pf.iterrows()
        ]
    cap = int(rt["MAX_PARALLEL_REQUESTS_PER_DAY"])
    est = min(cap, len(fallback)) if rt["PARALLEL_AI_ENABLED"] else 0   # upper bound: every eligible row fires
    return Plan(queries, bool(rt["PARALLEL_AI_ENABLED"]), cap, est, skipped, feeds,
                fallback if rt["PARALLEL_AI_ENABLED"] else [])


def full_parallel_rows(wb: Workbook, groups: str | None = None) -> list[PlannedQuery]:
    """One Parallel.ai web-search row per ACTIVE company (its Global query), ignoring the row's Enabled flag.

    Used only by an explicit full run, where the user has chosen to search every company.
    """
    sc = wb["Search Configuration"]
    cm = wb["Company Master"]
    cl = wb["Country-Language Master"].set_index("Geography ID")
    active = set(cm.loc[cm["Active?"] == "Yes", "Company ID"])
    df = sc[(sc["Source Type"] == "parallel_ai_fallback") & (sc["Geography ID"] == "GEO-001")
            & sc["Company ID"].isin(active)]
    g = _csv(groups)
    if g:
        names = cm[cm["Company / Organization"].isin(g)]["Company ID"]
        df = df[df["Company ID"].isin(g | set(names))]
    cm_pri = dict(zip(cm["Company ID"], cm["Default Search Priority"]))
    rows = []
    for _, r in df.iterrows():
        pri = cm_pri.get(r["Company ID"], r["Priority"])
        rows.append(PlannedQuery(
            config_id=r["Config ID"], company_id=r["Company ID"], monitoring_group=r["Monitoring Group"],
            geography_id=r["Geography ID"], geography=cl.at[r["Geography ID"], "Normalized Geography"],
            source_type="parallel_ai_fallback", priority=pri, cadence_hours=24, lookback_days=int(r["Lookback Days"]),
            max_results=int(r["Max Results"]), query=None if pd.isna(r["Search Query"]) else str(r["Search Query"]),
            url=None, language=None if pd.isna(r["Query Language Code"]) else str(r["Query Language Code"])))
    return sorted(rows, key=lambda q: (PRIORITY_ORDER.get(q.priority, 9), q.config_id))
