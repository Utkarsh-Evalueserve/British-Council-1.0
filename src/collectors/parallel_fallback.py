"""Parallel.ai Search fallback (PAID). Disabled by default.

A call is made only when ALL of these hold:
  (a) PARALLEL_AI_ENABLED is true in Runtime Config and the specific parallel_ai_fallback row is enabled,
  (b) a fallback trigger fired for that company (see ``evaluate_triggers``),
  (c) today's call count (UTC, persisted) is below MAX_PARALLEL_REQUESTS_PER_DAY,
and no kill switch is active. Every call is logged. The API key is read from the environment
(.env) and is never logged, printed, or stored.

API facts (from docs.parallel.ai, read 2026-12-07): POST {base}/v1/search, header ``x-api-key``;
body ``search_queries`` (required), ``objective``, ``mode`` (turbo|fast|basic|advanced),
``advanced_settings`` {``max_results``, ``location``, ``source_policy``{``after_date``,...}};
response ``results``[{``url``,``title``,``publish_date``,``excerpts``}], ``search_id``, ``usage``.
"""
from __future__ import annotations

import csv
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests
from sqlalchemy import select

from src.loader.workbook import Workbook
from src.planning.planner import PlannedQuery
from src.processing.dates import DateSelection
from src.processing.normalise import canonicalize_url, domain_of, strip_html
from src.storage.db import ArticleTag, FetchLog, PaidCall, RawArticle, Store, utcnow

log = logging.getLogger(__name__)

API_BASE = "https://api.parallel.ai"
MODES = {"turbo", "fast", "basic", "advanced"}
KILL_FILE = Path("config/PARALLEL_DISABLED")
PAID_LOG = Path("logs/paid_calls.csv")
FREE_FAILURE_OUTCOMES = {"error", "http_error", "none", "robots_disallowed", "access_restricted"}
DEFAULT_TRIGGERS = ("failed", "ambiguous", "metadata_gap")   # "zero" is opt-in
ALL_TRIGGERS = DEFAULT_TRIGGERS + ("zero",)
BASE_PRICE_RESULTS = 10      # requests include 10 results; more results cost extra, so we stay at 10
SNIPPET_CHARS = 300
_QUOTED = re.compile(r'"([^"]+)"')


# ----------------------------------------------------------------------------- switches
def kill_switch_reason(env: dict | None = None, kill_file: Path = KILL_FILE, no_paid: bool = False) -> str | None:
    """Why paid calls are blocked right now (None = no kill switch active)."""
    env = os.environ if env is None else env
    if no_paid:
        return "--no-paid flag"
    if str(env.get("PARALLEL_KILL_SWITCH", "")).strip().lower() in {"1", "true", "yes", "on"}:
        return "PARALLEL_KILL_SWITCH is set"
    if kill_file.exists():
        return f"kill file {kill_file} exists"
    return None


def fallback_blocked_reason(wb: Workbook, env: dict | None = None, no_paid: bool = False,
                            kill_file: Path = KILL_FILE, require_enabled: bool = True) -> str | None:
    """Pre-flight check (a): enabled in Runtime Config, mode valid, key present, no kill switch.

    ``require_enabled=False`` is used by an explicit full run (the user chose to search every company).
    """
    rt = wb.runtime
    if require_enabled and not rt["PARALLEL_AI_ENABLED"]:
        return "PARALLEL_AI_ENABLED is false in Runtime Config"
    if (k := kill_switch_reason(env, kill_file, no_paid)):
        return f"kill switch: {k}"
    if str(rt["PARALLEL_CREDIT_MODE"]).lower() not in MODES:
        return f"PARALLEL_CREDIT_MODE '{rt['PARALLEL_CREDIT_MODE']}' is not one of {sorted(MODES)}"
    if not (os.environ if env is None else env).get("PARALLEL_API_KEY", "").strip():
        return "PARALLEL_API_KEY is missing (put it in the .env file)"
    return None


# ----------------------------------------------------------------------------- request
def query_terms(boolean_query: str | None, fallback_name: str, limit: int = 3) -> list[str]:
    """Turn the workbook's boolean query into 1-3 short keyword queries (3-6 words each).

    Parallel wants plain keyword queries, not boolean syntax, so quoted names are extracted.
    """
    names = _QUOTED.findall(boolean_query or "") or [fallback_name]
    out: list[str] = []
    for n in names:
        words = n.replace("/", " ").split()[:5]
        if not words:
            continue
        q = " ".join(words + ["news"])
        if q not in out:
            out.append(q)
        if len(out) >= limit:
            break
    return out or [f"{fallback_name} news"]


def build_request(row: PlannedQuery, wb: Workbook, mode: str, window: DateSelection) -> dict:
    """Request body for /v1/search. ``max_results``/``location``/``source_policy`` go in advanced_settings."""
    cm = wb["Company Master"].set_index("Company ID")
    cl = wb["Country-Language Master"].set_index("Geography ID")
    c = cm.loc[row.company_id]
    aliases = [a.strip() for col in ("AKA / Brand Names", "Products / Services / Tests")
               for a in ([] if pd.isna(c[col]) else str(c[col]).split(";")) if a.strip()][:6]
    dates = ", ".join(d.isoformat() for d in window.dates)
    obj = (f"Find news articles published on {dates} about {c['Company / Organization']}"
           + (f" (also known as or offering: {', '.join(aliases)})" if aliases else "")
           + ". Include announcements, partnerships, product launches, regulation and market coverage"
           + (f", especially from {row.geography}" if row.geography_id != "GEO-001" else "") + ".")
    adv: dict = {"max_results": min(row.max_results, BASE_PRICE_RESULTS),
                 "source_policy": {"after_date": min(window.dates).isoformat()}}
    iso = str(cl.at[row.geography_id, "ISO / Market Code"]) if row.geography_id in cl.index else ""
    if re.fullmatch(r"[A-Z]{2}", iso):
        adv["location"] = iso.lower()
    return {"objective": obj,
            "search_queries": query_terms(row.query, str(c["Company / Organization"])),
            "mode": mode.lower(), "advanced_settings": adv}


class ParallelClient:
    """Minimal HTTP client. Never retries (each attempt may be billed) and never logs the key."""

    def __init__(self, api_key: str, user_agent: str, timeout: int, base: str = API_BASE,
                 session: requests.Session | None = None) -> None:
        self._key, self.ua, self.timeout, self.base = api_key, user_agent, timeout, base
        self.session = session or requests.Session()

    def search(self, body: dict) -> tuple[int | None, dict | None, str | None]:
        """Returns (http_status, json_or_None, error_text_or_None). Error text is key-free."""
        try:
            r = self.session.post(f"{self.base}/v1/search", json=body, timeout=self.timeout,
                                  headers={"x-api-key": self._key, "User-Agent": self.ua,
                                           "Content-Type": "application/json"})
        except requests.RequestException as exc:
            return None, None, f"{type(exc).__name__}"
        try:
            data = r.json()
        except ValueError:
            data = None
        if r.status_code == 200 and isinstance(data, dict):
            return 200, data, None
        msg = ""
        if isinstance(data, dict):
            msg = str((data.get("error") or {}).get("message") or data.get("message") or "")[:200]
        return r.status_code, None, f"HTTP {r.status_code} {msg}".strip()


# ----------------------------------------------------------------------------- triggers
def evaluate_triggers(store: Store, company_ids: set[str], window: DateSelection,
                      enabled: tuple[str, ...] = DEFAULT_TRIGGERS) -> dict[str, list[str]]:
    """Which companies have a documented fallback reason. Returns {company_id: [reason, ...]}.

    failed        latest free official-site attempt for the company failed / was blocked / found nothing usable
    ambiguous     an article on the selected dates has a needs_review (ambiguous) tag for the company
    metadata_gap  an accepted tag for the company sits on an article with no publication date (last 14 days)
    zero          (opt-in) no accepted tagged article on the selected dates from free sources
    """
    reasons: dict[str, list[str]] = {}
    with store.session() as s:
        if "failed" in enabled:
            latest: dict[str, FetchLog] = {}
            for fl in s.scalars(select(FetchLog).where(FetchLog.config_id.is_not(None)).order_by(FetchLog.id)):
                latest[fl.config_id] = fl
            for fl in latest.values():
                if fl.company_id in company_ids and fl.outcome in FREE_FAILURE_OUTCOMES:
                    reasons.setdefault(fl.company_id, []).append(f"free_source_failed:{fl.config_id}({fl.outcome})")
        arts = s.scalars(select(RawArticle).where(RawArticle.processed_at.is_not(None))).all()
        on_dates = {a.id for a in arts if window.contains(a.published_at.replace(tzinfo=timezone.utc) if a.published_at else None)}
        undated = {a.id for a in arts if a.published_at is None
                   and a.collected_at >= utcnow().replace(tzinfo=None) - timedelta(days=14)}
        tags = s.scalars(select(ArticleTag)).all()
        accepted_dates: dict[str, int] = {}
        for t in tags:
            if t.company_id not in company_ids:
                continue
            if "ambiguous" in enabled and t.status == "needs_review" and t.article_id in on_dates:
                reasons.setdefault(t.company_id, []).append("ambiguity_unresolved")
            if "metadata_gap" in enabled and t.status == "accepted" and t.article_id in undated:
                reasons.setdefault(t.company_id, []).append("metadata_gap_undated_article")
            if t.status == "accepted" and t.article_id in on_dates:
                accepted_dates[t.company_id] = accepted_dates.get(t.company_id, 0) + 1
    if "zero" in enabled:
        for cid in company_ids:
            if not accepted_dates.get(cid):
                reasons.setdefault(cid, []).append("zero_results_for_selected_dates")
    return {cid: sorted(set(r)) for cid, r in reasons.items()}


# ----------------------------------------------------------------------------- run
@dataclass
class FallbackStats:
    eligible_rows: int = 0
    triggered_rows: int = 0
    calls_made: int = 0
    calls_failed: int = 0
    results_found: int = 0
    articles_new: int = 0
    skipped_cap: int = 0
    used_today_before: int = 0
    cap: int = 0
    stopped_reason: str | None = None
    messages: list[str] = field(default_factory=list)


def _append_csv(row: PaidCall, path: Path = PAID_LOG) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with path.open("a", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(["timestamp_utc", "config_id", "company_id", "monitoring_group", "query", "reason",
                        "mode", "status", "http_status", "result_count", "new_articles", "search_id", "error"])
        w.writerow([row.called_at.isoformat(timespec="seconds"), row.config_id, row.company_id,
                    row.monitoring_group, row.query, row.reason, row.mode, row.status, row.http_status,
                    row.result_count, row.new_articles, row.search_id, row.error])


def parse_results(data: dict, row: PlannedQuery, run_id: int, window: DateSelection,
                  tagger=None) -> list[RawArticle]:
    """Results -> RawArticle (collection_method 'paid'). Exact-date filter on publish_date.

    A company is attached only when the entity tagger finds the queried company in the title or the
    returned excerpts (verified mention); otherwise it is left for the normal tagger. Only a 300-character
    excerpt is stored as the snippet.
    """
    out: list[RawArticle] = []
    for r in data.get("results", []):
        url, pd_raw = r.get("url"), r.get("publish_date")
        if not url or not pd_raw:
            continue                      # undated results cannot be confirmed for the selected dates
        try:
            published = datetime.fromisoformat(pd_raw[:10]).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if not window.contains(published):
            continue
        excerpts = r.get("excerpts") or []
        title = strip_html(r.get("title") or url)[:500]
        verified, alias = None, None
        if tagger is not None:
            tg = tagger.tag(title, strip_html(" ".join(excerpts))[:3000], domain_of(url))
            hit = next((m for m in tg.matches if m.company_id == row.company_id and m.status == "accepted"), None)
            if hit is not None:
                verified, alias = row.company_id, hit.matched_alias
        out.append(RawArticle(
            run_id=run_id, source_key=row.config_id, config_id=row.config_id, feed_id=None, company_id=verified, verified_alias=alias,
            geography_id=row.geography_id, source_type="parallel_ai_fallback", collection_method="paid",
            guid=url, title=title, url=url, canonical_url=canonicalize_url(url),
            source_name=domain_of(url), publisher_domain=domain_of(url),
            snippet=(strip_html(excerpts[0])[:SNIPPET_CHARS] or None) if excerpts else None,
            published_at=published.replace(tzinfo=None), query_language=row.language))
    return out


def run_fallback(wb: Workbook, store: Store, rows: list[PlannedQuery], window: DateSelection, run_id: int,
                 client: ParallelClient | None, triggers: tuple[str, ...] = DEFAULT_TRIGGERS,
                 no_paid: bool = False, env: dict | None = None, kill_file: Path = KILL_FILE,
                 csv_path: Path | None = PAID_LOG, tagger=None, all_companies: bool = False) -> FallbackStats:
    """Evaluate triggers, then call Parallel.ai for triggered rows until the daily cap is reached.

    ``all_companies=True`` (explicit full run) skips the trigger rule and the PARALLEL_AI_ENABLED switch and
    searches every given row; the daily cap, kill switches and call log still apply.
    """
    rt = wb.runtime
    stats = FallbackStats(eligible_rows=len(rows), cap=int(rt["MAX_PARALLEL_REQUESTS_PER_DAY"]))
    if (why := fallback_blocked_reason(wb, env, no_paid, kill_file, require_enabled=not all_companies)):
        stats.stopped_reason = why
        return stats
    stats.used_today_before = store.paid_calls_today()
    reasons = ({r.company_id: ["full_run:all_companies"] for r in rows} if all_companies
               else evaluate_triggers(store, {r.company_id for r in rows}, window, triggers))
    todo = [r for r in rows if r.company_id in reasons]
    stats.triggered_rows = len(todo)
    if client is None:
        stats.stopped_reason = "no API client"
        return stats
    seen_companies: set[tuple[str, str]] = set()
    consecutive_errors = 0
    for row in todo:                                     # rows are already ordered High -> Low priority
        if (k := kill_switch_reason(env, kill_file, no_paid)):   # re-checked before every call
            stats.stopped_reason = f"kill switch: {k}"
            break
        key = (row.company_id, row.geography_id)
        if key in seen_companies:
            continue
        seen_companies.add(key)
        if store.paid_calls_today() >= stats.cap:
            stats.skipped_cap += 1
            stats.stopped_reason = f"daily cap of {stats.cap} reached"
            continue
        body = build_request(row, wb, str(rt["PARALLEL_CREDIT_MODE"]), window)
        call_id = store.reserve_paid_call(
            run_id=run_id, config_id=row.config_id, company_id=row.company_id,
            monitoring_group=row.monitoring_group, mode=body["mode"],
            query=json.dumps({"search_queries": body["search_queries"], "objective": body["objective"]},
                             ensure_ascii=False),
            reason="; ".join(reasons[row.company_id]))
        status, data, err = client.search(body)
        stats.calls_made += 1
        fields: dict = {"http_status": status}
        if data is not None:
            arts = parse_results(data, row, run_id, window, tagger)
            new = store.add_articles(arts)
            fields.update(status="ok", result_count=len(data.get("results", [])), new_articles=new,
                          search_id=data.get("search_id"), usage=json.dumps(data.get("usage")))
            stats.results_found += len(data.get("results", []))
            stats.articles_new += new
            consecutive_errors = 0
        else:
            fields.update(status="error", error=err)
            stats.calls_failed += 1
            stats.messages.append(f"{row.config_id}: {err}")
            consecutive_errors += 1
            if status in (401, 403):
                stats.stopped_reason = f"API rejected the key (HTTP {status}); no more paid calls this run"
            elif status == 429:
                stats.stopped_reason = "rate limited (HTTP 429); no more paid calls this run"
            elif consecutive_errors >= 3:
                stats.stopped_reason = "3 consecutive errors; paid calls stopped for this run"
        done = store.finish_paid_call(call_id, **fields)
        if csv_path is not None:
            _append_csv(done, csv_path)
        if stats.stopped_reason and stats.stopped_reason.startswith(("API rejected", "rate limited", "3 consecutive")):
            break
    return stats
