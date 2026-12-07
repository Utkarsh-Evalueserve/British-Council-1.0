"""CLI entry point for the Ed-Tech news monitoring tool (Phase 1: load, validate, dry-run)."""
from __future__ import annotations

import argparse
import logging
import sys
from collections import Counter

from dotenv import load_dotenv

from src.loader import WorkbookValidationError, load_workbook
from src.planning.planner import build_plan

DEFAULT_WORKBOOK = "config/news_monitoring_master.xlsx"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Ed-Tech global news monitoring tool")
    p.add_argument("--workbook", default=DEFAULT_WORKBOOK, help="path to the master Excel workbook")
    p.add_argument("--validate-only", action="store_true", help="load and validate, then exit")
    p.add_argument("--dry-run", action="store_true",
                   help="print planned queries and estimated Parallel.ai calls; no network calls")
    p.add_argument("--check-feeds", action="store_true",
                   help="test every feed in the Publisher Feeds tab (live network, nothing stored)")
    p.add_argument("--date", help="exact publication date(s), UTC, for --collect/--export: "
                   "2026-12-05  |  2026-12-03,2026-12-05  |  2026-12-01..2026-12-05. If omitted you are asked.")
    p.add_argument("--fallback", action="store_true",
                   help="PAID Parallel.ai fallback for triggered companies (needs PARALLEL_AI_ENABLED, key, cap)")
    p.add_argument("--triggers", default="failed,ambiguous,metadata_gap",
                   help="fallback triggers to use: failed, ambiguous, metadata_gap, zero (zero is opt-in)")
    p.add_argument("--no-paid", action="store_true", help="kill switch for this run: never call Parallel.ai")
    p.add_argument("--full", action="store_true",
                   help="SIMPLE MODE: for the date you give, search EVERY company in the workbook via Parallel.ai web search, "
                        "its own website and the publisher feeds; then tag, de-duplicate and export")
    p.add_argument("--max-paid", type=int, default=0,
                   help="with --full: raise/lower the Parallel.ai call limit for this run only (default: the Runtime Config cap)")
    p.add_argument("--run-all", action="store_true",
                   help="for the dates you give: collect free sources -> process -> paid fallback (if allowed) -> process -> export")
    p.add_argument("--report", action="store_true", help="print the run report for --date (also saved to output/)")
    p.add_argument("--since", help="report period start, YYYY-MM-DD UTC (default: start of today)")
    p.add_argument("--purge-old", action="store_true",
                   help="show articles older than DATA_RETENTION_DAYS (add --yes to actually delete them)")
    p.add_argument("--yes", action="store_true", help="confirm a destructive action such as --purge-old")
    p.add_argument("--export", action="store_true",
                   help="write processed, de-duplicated, company-tagged articles to output/*.xlsx and .csv")
    p.add_argument("--include-untagged", action="store_true", help="with --export: also list articles with no company tag")
    p.add_argument("--check-sites", action="store_true",
                   help="discover how to follow each official site (RSS / sitemap / page) and show the result")
    p.add_argument("--force", action="store_true", help="ignore cadence: fetch even if fetched recently")
    p.add_argument("--process", action="store_true",
                   help="tag, geo-tag and deduplicate articles already stored in --db")
    p.add_argument("--samples", action="store_true",
                   help="run samples/sample_articles.csv through tagging, geo and dedup and print results")
    p.add_argument("--poc", action="store_true",
                   help="use the POC subset in config/poc_subset.json (overrides --groups/--countries)")
    p.add_argument("--groups", help="subset: comma-separated Company IDs or group names")
    p.add_argument("--countries", help="subset: comma-separated Geography IDs, ISO codes or names")
    p.add_argument("--collect", action="store_true",
                   help="run enabled google_news_rss queries (live network) and store results")
    p.add_argument("--source", choices=["publisher_rss", "official_site", "all", "google_news_rss"], default="publisher_rss",
                   help="free source to collect (google_news_rss is blocked by its robots.txt)")
    p.add_argument("--db", default="sqlite:///data/news_monitor.sqlite", help="SQLAlchemy database URL")
    p.add_argument("--max-queries", type=int, default=0, help="safety cap on queries this run (0 = no cap)")
    p.add_argument("--show", type=int, default=25, help="queries to list in dry-run (0 = all)")
    return p.parse_args(argv)


def run_collect(wb, args) -> int:
    """Phase 2: free collection (publisher RSS by default) for the plan or POC subset."""
    from src.collectors.google_news_rss import collect_google_news
    from src.collectors.http import PoliteFetcher
    from src.collectors.publisher_rss import collect_publisher_feeds
    from src.storage.db import Store

    rt = wb.runtime
    if rt["RUN_MODE"] == "production" and rt.user_agent_is_placeholder:
        print("Refusing live run: USER_AGENT in Runtime Config still has the 'contact-email' "
              "placeholder. Put a real contact there first.", file=sys.stderr)
        return 3
    window = resolve_dates(args)
    if window is None:
        return 2
    print("Note: feeds and newsroom pages only show recent items (days to weeks), so older dates may return little.")
    plan = build_plan(wb, args.groups, args.countries)
    fetcher = PoliteFetcher(rt["USER_AGENT"], rt["FETCH_TIMEOUT_SECONDS"], rt["MAX_RETRIES"],
                            rt["RETRY_BACKOFF_FACTOR"], rt["RESPECT_ROBOTS_TXT"])
    store = Store(args.db)
    run_id = store.start_run(f"source={args.source} dates={window.label()} groups={args.groups} countries={args.countries}",
                             kind="collect", dates_label=window.label())
    from src.collectors.google_news_rss import CollectStats
    from src.collectors.official_site import collect_official_sites
    from src.collectors.publisher_rss import is_feed_due

    total = CollectStats()

    def add(st) -> None:
        for f in ("queries_attempted", "queries_ok", "articles_found", "articles_new", "outside_lookback",
                  "robots_blocked", "errors"):
            setattr(total, f, getattr(total, f) + getattr(st, f))
        total.error_messages += st.error_messages

    if args.source in ("publisher_rss", "all"):
        feeds = [f for f in plan.feeds if is_feed_due(store, f, args.force or window is not None)]
        feeds = feeds[: args.max_queries] if args.max_queries else feeds
        if not feeds:
            print("No enabled/due publisher feeds for this selection (enable verified feeds in the 'Publisher Feeds' tab).")
        else:
            print(f"Collecting {len(feeds)} publisher feeds")
            add(collect_publisher_feeds(feeds, fetcher, store, run_id, rt["MAX_RESULTS_PER_QUERY"], window))
    if args.source in ("official_site", "all"):
        sites = [q for q in plan.queries if q.source_type == "official_site"]
        sites = sites[: args.max_queries] if args.max_queries else sites
        print(f"Collecting {len(sites)} official sites (first run also discovers each site's feed/sitemap)")
        add(collect_official_sites(sites, fetcher, store, run_id, rt["MAX_RESULTS_PER_QUERY"], args.force, window))
    if args.source == "google_news_rss":
        if not rt["GOOGLE_NEWS_RSS_ENABLED"]:
            print("GOOGLE_NEWS_RSS_ENABLED is false in Runtime Config.", file=sys.stderr)
            return 3
        queries = [q for q in plan.queries if q.source_type == "google_news_rss"]
        queries = queries[: args.max_queries] if args.max_queries else queries
        print(f"Collecting {len(queries)} google_news_rss queries")
        add(collect_google_news(queries, fetcher, store, run_id, rt["MAX_RESULTS_PER_QUERY"], window))
    stats = total
    store.finish_run(run_id, {k: v for k, v in vars(stats).items() if k != "error_messages"})
    print(f"Run {run_id}: attempted={stats.queries_attempted} ok={stats.queries_ok} "
          f"articles={stats.articles_found} new={stats.articles_new} "
          f"not_on_selected_dates_or_undated={stats.outside_lookback} robots_blocked={stats.robots_blocked} "
          f"errors={stats.errors}")
    for msg in stats.error_messages[:10]:
        print(f"  error: {msg}")
    return 0


def run_check_sites(wb, args) -> int:
    """Discover (and cache) the collection strategy for each planned official site."""
    from src.collectors.http import PoliteFetcher
    from src.collectors.official_site import get_strategy
    from src.storage.db import Store

    rt = wb.runtime
    if rt["RUN_MODE"] == "production" and rt.user_agent_is_placeholder:
        print("Refusing: set a real contact in USER_AGENT (Runtime Config tab) first.", file=sys.stderr)
        return 3
    plan = build_plan(wb, args.groups, args.countries)
    sites = [q for q in plan.queries if q.source_type == "official_site"]
    sites = sites[: args.max_queries] if args.max_queries else sites
    fetcher = PoliteFetcher(rt["USER_AGENT"], rt["FETCH_TIMEOUT_SECONDS"], rt["MAX_RETRIES"],
                            rt["RETRY_BACKOFF_FACTOR"], rt["RESPECT_ROBOTS_TXT"])
    store = Store(args.db)
    print(f"Discovering {len(sites)} sites (several polite requests each; this can take a while)...\n")
    for q in sites:
        st = get_strategy(fetcher, store, q, refresh=args.force)
        print(f"{st.kind.upper():<10} {q.config_id} {q.monitoring_group[:28]:<28} {st.endpoint or st.page_url or '-'}  {st.notes}")
    print("\nRSS/SITEMAP/PAGE = will be collected. BLOCKED/RESTRICTED = site says no (not bypassed). NONE/ERROR = nothing usable.")
    return 0


def run_check_feeds(wb) -> int:
    """Probe all feeds (enabled or not) and print a verdict per feed."""
    from dataclasses import replace as _r
    from src.collectors.http import PoliteFetcher
    from src.collectors.publisher_rss import check_feed
    from src.planning.planner import PlannedFeed

    rt = wb.runtime
    if rt["RUN_MODE"] == "production" and rt.user_agent_is_placeholder:
        print("Refusing: set a real contact in USER_AGENT (Runtime Config tab) first.", file=sys.stderr)
        return 3
    pf = wb["Publisher Feeds"]
    fetcher = PoliteFetcher(rt["USER_AGENT"], rt["FETCH_TIMEOUT_SECONDS"], rt["MAX_RETRIES"],
                            rt["RETRY_BACKOFF_FACTOR"], rt["RESPECT_ROBOTS_TXT"])
    print(f"Checking {len(pf)} feeds (one request each, polite delays)...\n")
    for _, r in pf.iterrows():
        feed = PlannedFeed(r["Feed ID"], r["Publisher"], r["Feed URL"], r["Geography ID"],
                           r["Language BCP-47"], r["Priority"], 24, 30, 100)
        c = check_feed(fetcher, feed)
        print(f"{c['verdict']:<8} {c['feed_id']}  {c['publisher']:<28} items={c['items']:<4} "
              f"newest={c['newest'] or '-':<11} {c['detail']}")
    print("\nOK = safe to enable. Set 'Enabled by Default?' to Yes only for OK feeds.")
    return 0


def _since(args):
    """Report period start: --run-all start time, --since date, or start of today (UTC)."""
    from datetime import datetime

    from src.reporting.report import start_of_today
    if getattr(args, "_since_dt", None) is not None:
        return args._since_dt
    if args.since:
        return datetime.fromisoformat(args.since)
    return start_of_today()


def _write_report(rep, sel) -> str:
    from pathlib import Path
    out = Path("output")
    out.mkdir(exist_ok=True)
    path = out / f"run_report_{sel.label()}.txt"
    path.write_text(rep.text + "\n", encoding="utf-8")
    return str(path)


def run_report_cmd(wb, args) -> int:
    from src.reporting.report import build_report
    from src.storage.db import Store
    sel = resolve_dates(args)
    if sel is None:
        return 2
    rep = build_report(Store(args.db), wb, sel, _since(args))
    print("\n" + rep.text + f"\n\nSaved: {_write_report(rep, sel)}")
    return 0


def run_export_cmd(wb, args) -> int:
    from src.reporting.export import export
    from src.reporting.report import build_report
    from src.storage.db import Store

    sel = resolve_dates(args)
    if sel is None:
        return 2
    store = Store(args.db)
    rep = build_report(store, wb, sel, _since(args))
    csv_p, xlsx_p, n = export(store, wb, include_untagged=args.include_untagged, window=sel, report=rep)
    print(f"Exported {n} article rows\n  {xlsx_p}\n  {csv_p}")
    print("\n" + rep.text + f"\n\nSaved: {_write_report(rep, sel)}")
    return 0


def run_purge_cmd(wb, args) -> int:
    from src.storage.db import Store
    days = int(wb.runtime["DATA_RETENTION_DAYS"])
    res = Store(args.db).purge_older_than(days, dry_run=not args.yes)
    verb = "Deleted" if args.yes else "Would delete (add --yes to do it)"
    print(f"{verb}: {res['articles']} articles older than {days} days (tags {res['tags']}, geo {res['geo']}, rejections {res['rejected']})")
    return 0


def run_fallback_cmd(wb, args) -> int:
    """Paid Parallel.ai fallback: only if enabled + triggered + under the daily cap."""
    import os

    from src.collectors.parallel_fallback import (ALL_TRIGGERS, ParallelClient, fallback_blocked_reason,
                                                  run_fallback)
    from src.storage.db import Store

    rt = wb.runtime
    sel = resolve_dates(args)
    if sel is None:
        return 2
    triggers = tuple(t.strip() for t in args.triggers.split(",") if t.strip())
    bad = [t for t in triggers if t not in ALL_TRIGGERS]
    if bad:
        print(f"Unknown trigger(s) {bad}; choose from {list(ALL_TRIGGERS)}", file=sys.stderr)
        return 2
    if (why := fallback_blocked_reason(wb, no_paid=args.no_paid)):
        print(f"Parallel.ai NOT used: {why}")
        return 0
    if rt["RUN_MODE"] == "production" and rt.user_agent_is_placeholder:
        print("Refusing: set a real contact in USER_AGENT (Runtime Config tab) first.", file=sys.stderr)
        return 3
    plan = build_plan(wb, args.groups, args.countries)
    store = Store(args.db)
    run_id = store.start_run(f"fallback dates={sel.label()} triggers={','.join(triggers)}",
                             kind="fallback", dates_label=sel.label())
    client = ParallelClient(os.environ["PARALLEL_API_KEY"], rt["USER_AGENT"], rt["FETCH_TIMEOUT_SECONDS"])
    st = run_fallback(wb, store, plan.fallback, sel, run_id, client, triggers, args.no_paid)
    store.finish_run(run_id, {k: v for k, v in vars(st).items() if k != "messages"})
    print(f"Parallel.ai: eligible rows={st.eligible_rows} triggered={st.triggered_rows} "
          f"calls made={st.calls_made} failed={st.calls_failed} results={st.results_found} "
          f"new articles={st.articles_new}")
    print(f"  daily cap: {st.used_today_before + st.calls_made}/{st.cap} used today (UTC); skipped for cap: {st.skipped_cap}")
    if st.stopped_reason:
        print(f"  stopped: {st.stopped_reason}")
    for msg in st.messages[:10]:
        print(f"  error: {msg}")
    if st.eligible_rows == 0:
        print("  No enabled parallel_ai_fallback rows for this selection (set rows to Yes in Search Configuration).")
    print("  Every call is logged in the database (paid_calls) and logs/paid_calls.csv.")
    return 0


def run_full_cmd(wb, args) -> int:
    """One command: web search (Parallel.ai) + company sites + publisher feeds for ALL companies, one date set."""
    import os
    from dataclasses import replace
    from datetime import datetime, timezone

    from src.collectors.parallel_fallback import ParallelClient, fallback_blocked_reason, run_fallback
    from src.loader.runtime_config import RuntimeConfig
    from src.planning.planner import build_plan, full_parallel_rows
    from src.processing.entity_tagger import EntityTagger
    from src.storage.db import Store

    sel = resolve_dates(args)
    if sel is None:
        return 2
    args.date = ",".join(d.isoformat() for d in sel.dates)
    if args.max_paid:
        wb = replace(wb, runtime=RuntimeConfig({**wb.runtime.values, "MAX_PARALLEL_REQUESTS_PER_DAY": args.max_paid}))
    rt = wb.runtime
    if rt["RUN_MODE"] == "production" and rt.user_agent_is_placeholder:
        print("Refusing: set a real contact in USER_AGENT (Runtime Config tab) first.", file=sys.stderr)
        return 3
    use_paid = not args.no_paid
    if use_paid and (why := fallback_blocked_reason(wb, require_enabled=False)):
        print(f"Cannot use Parallel.ai: {why}.\nFix that, or add --no-paid to run without web search.", file=sys.stderr)
        return 3
    plan = build_plan(wb, args.groups, args.countries)
    rows = full_parallel_rows(wb, args.groups) if use_paid else []
    store = Store(args.db)
    used, cap = store.paid_calls_today(), int(rt["MAX_PARALLEL_REQUESTS_PER_DAY"])
    sites = [q for q in plan.queries if q.source_type == "official_site"]
    print("\nFULL RUN PLAN")
    print(f"  Dates (publication date, UTC): {', '.join(d.isoformat() for d in sel.dates)}")
    print(f"  1) Parallel.ai web search : {len(rows)} companies (mode {rt['PARALLEL_CREDIT_MODE']}); "
          f"daily limit {cap}, already used today {used}" if use_paid else "  1) Parallel.ai web search : OFF (--no-paid)")
    if use_paid and len(rows) > cap - used:
        print(f"     NOTE: only {max(cap - used, 0)} of {len(rows)} companies fit under the limit (High priority first). "
              f"Add --max-paid {len(rows) + used} to cover all of them.")
    if use_paid:
        print("     Cost: one paid request per company. Parallel.ai listed 'fast' mode at about $1 per 1,000 requests "
              "(checked 2026-12-07; confirm on their pricing page).")
    print(f"  2) Company websites       : {len(sites)} enabled sites (RSS / sitemap / newsroom page)")
    print(f"  3) Publisher feeds        : {len(plan.feeds)} enabled feeds")
    if not args.yes:
        if not sys.stdin.isatty():
            print("Add --yes to confirm when running without a keyboard.", file=sys.stderr)
            return 2
        if input("Start now? [y/N]: ").strip().lower() not in {"y", "yes"}:
            print("Cancelled. Nothing was run.")
            return 0
    args.source = "all"
    args._since_dt = datetime.now(timezone.utc).replace(tzinfo=None)

    def parallel_step(w, a) -> int:
        if not use_paid:
            print("Skipped (--no-paid).")
            return 0
        run_id = store.start_run(f"full web search dates={sel.label()}", kind="fallback", dates_label=sel.label())
        client = ParallelClient(os.environ["PARALLEL_API_KEY"], w.runtime["USER_AGENT"], w.runtime["FETCH_TIMEOUT_SECONDS"])
        st = run_fallback(w, store, rows, sel, run_id, client, no_paid=a.no_paid, tagger=EntityTagger(w), all_companies=True)
        store.finish_run(run_id, {k: v for k, v in vars(st).items() if k != "messages"})
        print(f"Parallel.ai: companies searched={st.calls_made} (failed {st.calls_failed}), results={st.results_found}, "
              f"new articles={st.articles_new}; limit use {st.used_today_before + st.calls_made}/{st.cap}")
        if st.stopped_reason:
            print(f"  stopped: {st.stopped_reason}")
        for msg in st.messages[:10]:
            print(f"  error: {msg}")
        return 0

    steps = (("1/4 COLLECT: company websites + publisher feeds", run_collect), ("2/4 PROCESS", run_process_cmd),
             ("3/4 WEB SEARCH: Parallel.ai for every company", parallel_step), ("3b PROCESS", run_process_cmd),
             ("4/4 EXPORT + RUN REPORT", run_export_cmd))
    for title, fn in steps:
        print(f"\n=== {title} ===")
        code = fn(wb, args)
        if code not in (0, None):
            print(f"Stopped at '{title}' (exit code {code}).", file=sys.stderr)
            return code
    return 0


def run_all_cmd(wb, args) -> int:
    """Chain the whole run for dates the user entered; paid fallback only when allowed."""
    sel = resolve_dates(args)
    if sel is None:
        return 2
    from datetime import datetime, timezone
    args.date = ",".join(d.isoformat() for d in sel.dates)   # reuse without prompting again
    args.source = "all"
    args._since_dt = datetime.now(timezone.utc).replace(tzinfo=None)   # report covers only this run
    for step, fn in (("COLLECT (free sources)", run_collect), ("PROCESS", run_process_cmd),
                     ("PAID FALLBACK", run_fallback_cmd), ("PROCESS", run_process_cmd),
                     ("EXPORT", run_export_cmd)):
        print(f"\n=== {step} ===")
        code = fn(wb, args)
        if code not in (0, None):
            print(f"Stopped at step '{step}' (exit code {code}).", file=sys.stderr)
            return code
    return 0


def run_process_cmd(wb, args) -> int:
    """Phase 3: tag + geo-tag + dedup stored articles."""
    from src.processing.entity_tagger import EntityTagger
    from src.processing.geo_tagger import GeoTagger
    from src.processing.pipeline import process_articles
    from src.storage.db import Store

    store = Store(args.db)
    run_id = store.start_run("process", kind="process")
    stats = process_articles(store, EntityTagger(wb), GeoTagger(wb),
                             wb.runtime["FUZZY_TITLE_THRESHOLD"], wb.runtime["DEDUP_WINDOW_DAYS"])
    store.finish_run(run_id, vars(stats))
    for k, v in vars(stats).items():
        print(f"  {k}: {v}")
    return 0


def run_samples_cmd(wb) -> int:
    """Print tagging / geo / dedup outcomes for the bundled sample articles."""
    from src.processing.samples import describe, load_samples, run_samples

    store, ids, stats = run_samples(wb)
    notes = {r["sample_id"]: r["note"] for r in load_samples()}
    for d in describe(store, ids):
        print(f"{d['sample_id']}  {d['title'][:62]}")
        print(f"      tags   : accepted={d['accepted']} review={d['review']}")
        for t in d["tags"]:
            print(f"               {t[0]} via '{t[1]}' [{t[2]}] conf={t[3]} {t[4] or ''}")
        print(f"      geo    : {d['geo']}   dedup: dup_of={d['duplicate_of']} cluster={d['cluster']} "
              f"rule={d['rule']} story={d['story']}")
        print(f"      note   : {notes[d['sample_id']]}")
    print("\nSummary:", vars(stats))
    return 0


def resolve_dates(args):
    """Return the user's DateSelection. Never guesses: asks, or stops if it cannot ask."""
    from src.processing.dates import parse_dates

    spec = args.date
    if not spec:
        if not sys.stdin.isatty():
            print("Please give the date(s) you want with --date (e.g. --date 2026-12-05, "
                  "--date 2026-12-03,2026-12-05 or --date 2026-12-01..2026-12-05).", file=sys.stderr)
            return None
        print("Which publication date(s) do you want data for? (UTC)\n"
              "  one date: 2026-12-05   several: 2026-12-03,2026-12-05   range: 2026-12-01..2026-12-05")
        spec = input("Date(s): ").strip()
    try:
        sel = parse_dates(spec)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return None
    print(f"Dates selected ({len(sel.dates)}): {', '.join(d.isoformat() for d in sel.dates)}")
    return sel


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # native-script names must print on Windows consoles
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if args.poc:
        import json
        poc = json.load(open("config/poc_subset.json", encoding="utf-8"))
        args.groups, args.countries = ",".join(poc["groups"]), ",".join(poc["countries"])
    load_dotenv()  # reads .env (PARALLEL_API_KEY); the key is never printed
    try:
        wb = load_workbook(args.workbook)
    except WorkbookValidationError as exc:
        print(exc, file=sys.stderr)
        return 2
    logging.basicConfig(level=wb.runtime["LOG_LEVEL"], format="%(asctime)s %(levelname)s %(message)s")

    print(f"Workbook OK: {args.workbook}")
    for metric, (actual, exp) in wb.qa_counts.items():
        tag = "PASS" if actual == exp else "note"
        print(f"  [{tag}] {metric}: {actual} (workbook default {exp})" if tag == "note"
              else f"  [PASS] {metric}: {actual} (expected {exp})")
    for w in wb.warnings:
        print(f"  [note] {w}")
    if wb.runtime.user_agent_is_placeholder:
        print("  [warn] USER_AGENT still contains 'contact-email'. Set a real contact in "
              "Runtime Config before any live run (live runs are blocked in production mode).")

    if args.validate_only:
        return 0
    if args.samples:
        return run_samples_cmd(wb)
    if args.check_feeds:
        return run_check_feeds(wb)
    if args.check_sites:
        return run_check_sites(wb, args)
    if args.full:
        return run_full_cmd(wb, args)
    if args.purge_old:
        return run_purge_cmd(wb, args)
    if args.report:
        return run_report_cmd(wb, args)
    if args.run_all:
        return run_all_cmd(wb, args)
    if args.fallback:
        return run_fallback_cmd(wb, args)
    if args.export:
        return run_export_cmd(wb, args)
    if args.process:
        return run_process_cmd(wb, args)
    if args.collect and not args.dry_run:
        return run_collect(wb, args)
    if not args.dry_run:
        print("Use --validate-only, --dry-run or --collect.")
        return 0

    plan = build_plan(wb, args.groups, args.countries)
    print("\nDRY RUN - no network calls made\n")
    if args.date:
        sel = resolve_dates(args)
        if sel is None:
            return 2
        print("A real --collect/--export would use exactly these dates (publication date, UTC).\n")
    by = Counter((q.source_type, q.priority) for q in plan.queries)
    print(f"Planned queries: {len(plan.queries)}")
    for (src, pri), n in sorted(by.items()):
        print(f"  {src:<18} {pri:<7} {n}")
    for src in plan.skipped_disabled_sources:
        print(f"  (source {src} is switched off in Runtime Config / workbook: nothing planned)")
    print(f"Publisher feeds enabled: {len(plan.feeds)}")
    print(f"\nParallel.ai: enabled={plan.parallel_enabled}, daily cap={plan.parallel_daily_cap}, "
          f"eligible fallback rows={len(plan.fallback)}, "
          f"estimated calls this run (upper bound, only if triggers fire)={plan.parallel_calls_estimate}")
    from src.collectors.parallel_fallback import fallback_blocked_reason
    why = fallback_blocked_reason(wb, no_paid=args.no_paid)
    print("  Paid calls would be: " + (f"BLOCKED ({why})" if why else "ALLOWED when a trigger fires (still capped)"))
    limit = len(plan.queries) if args.show == 0 else args.show
    print(f"\nFirst {min(limit, len(plan.queries))} of {len(plan.queries)} (priority, cadence order):")
    for q in plan.queries[:limit]:
        target = q.query if q.query else q.url
        print(f"  {q.config_id} {q.priority:<6} {q.cadence_hours:>3}h {q.source_type:<15} "
              f"{q.company_id} {q.geography_id} [{q.language or '-'}] {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
