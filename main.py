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
    p.add_argument("--groups", help="subset: comma-separated Company IDs or group names")
    p.add_argument("--countries", help="subset: comma-separated Geography IDs, ISO codes or names")
    p.add_argument("--show", type=int, default=25, help="queries to list in dry-run (0 = all)")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # native-script names must print on Windows consoles
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    load_dotenv()  # reads .env (PARALLEL_API_KEY); the key is never printed
    try:
        wb = load_workbook(args.workbook)
    except WorkbookValidationError as exc:
        print(exc, file=sys.stderr)
        return 2
    logging.basicConfig(level=wb.runtime["LOG_LEVEL"], format="%(asctime)s %(levelname)s %(message)s")

    print(f"Workbook OK: {args.workbook}")
    for metric, (actual, exp) in wb.qa_counts.items():
        print(f"  [PASS] {metric}: {actual} (expected {exp})")
    for w in wb.warnings:
        print(f"  [note] {w}")
    if wb.runtime.user_agent_is_placeholder:
        print("  [warn] USER_AGENT still contains 'contact-email'. Set a real contact in "
              "Runtime Config before any live run (live runs are blocked in production mode).")

    if args.validate_only:
        return 0
    if not args.dry_run:
        print("Phase 1 supports --validate-only and --dry-run only (collectors arrive in Phase 2).")
        return 0

    plan = build_plan(wb, args.groups, args.countries)
    print("\nDRY RUN - no network calls made\n")
    by = Counter((q.source_type, q.priority) for q in plan.queries)
    print(f"Planned queries: {len(plan.queries)}")
    for (src, pri), n in sorted(by.items()):
        print(f"  {src:<18} {pri:<7} {n}")
    for src in plan.skipped_disabled_sources:
        print(f"  (source {src} is switched off in Runtime Config / workbook: nothing planned)")
    print(f"\nParallel.ai: enabled={plan.parallel_enabled}, daily cap={plan.parallel_daily_cap}, "
          f"estimated calls this run={plan.parallel_calls_estimate}")
    limit = len(plan.queries) if args.show == 0 else args.show
    print(f"\nFirst {min(limit, len(plan.queries))} of {len(plan.queries)} (priority, cadence order):")
    for q in plan.queries[:limit]:
        target = q.query if q.query else q.url
        print(f"  {q.config_id} {q.priority:<6} {q.cadence_hours:>3}h {q.source_type:<15} "
              f"{q.company_id} {q.geography_id} [{q.language or '-'}] {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
