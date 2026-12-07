import argparse
import sqlite3
from datetime import date, datetime, timedelta

import openpyxl
import pytest

import main as cli
from src.processing.dates import parse_dates
from src.processing.samples import run_samples
from src.reporting.export import export
from src.reporting.report import build_report
from src.storage.db import FetchLog, RawArticle, Store

TODAY = date(2026, 12, 7)
WIN = parse_dates("2026-12-05", TODAY)
LONG_AGO = datetime(2000, 1, 1)


def seeded(wb):
    store, ids, _ = run_samples(wb)
    run = store.start_run("collect", kind="collect", dates_label=WIN.label())
    for cfg, outcome, found, new, st in [("PF-001", "ok", 10, 8, "publisher_rss"), ("PF-002", "http_error", 0, 0, "publisher_rss"),
                                         ("SC-0002", "robots_disallowed", 0, 0, "official_site"),
                                         ("SC-0005", "access_restricted", 0, 0, "official_site"),
                                         ("SC-0008", "ok", 5, 5, "official_site")]:
        store.add_fetch_log(FetchLog(run_id=run, config_id=None if cfg.startswith("PF") else cfg,
                                     feed_id=cfg if cfg.startswith("PF") else None, company_id="CAP-001",
                                     geography_id="GEO-001", url="https://x.example.com", outcome=outcome,
                                     items_found=found, items_new=new, source_type=st, error="boom" if outcome == "http_error" else None))
    store.finish_run(run, {"outside_lookback": 42})
    cid = store.reserve_paid_call(run_id=run, config_id="SC-0003", company_id="CAP-001", monitoring_group="ABA English",
                                  mode="fast", query="{}", reason="free_source_failed")
    store.finish_paid_call(cid, status="ok", http_status=200, result_count=4, new_articles=2)
    return store


def metric(rep, name):
    return next(v for s, m, v in rep.rows if m.strip() == name.strip())


def test_report_covers_required_items(wb):
    rep = build_report(seeded(wb), wb, WIN, LONG_AGO)
    assert metric(rep, "Free queries/sources attempted") == 5
    assert "1 blocked by robots.txt" in metric(rep, "official_site") and "1 access-restricted" in metric(rep, "official_site")
    assert metric(rep, "Items dropped (not on the selected dates, or undated)") == 42
    assert metric(rep, "Duplicates removed (exact URL / same publisher+title+day)") == 2    # D02, D03
    assert metric(rep, "Duplicates removed (near-identical title)") == 1                     # D05
    assert metric(rep, "Tags needing human review") >= 3                                      # S10, S13, S15
    assert metric(rep, "Calls this period").startswith("1 (1 ok")
    assert metric(rep, "Daily cap used today (UTC)") == "1 of 100"
    assert metric(rep, "Problems logged (failed / blocked / restricted / unusable)") == 3
    assert metric(rep, "of which real failures") == 1
    assert "RUN REPORT" in rep.text and "PROBLEMS" in rep.text and len(rep.errors) == 3 and len(rep.paid) == 1


def test_report_warns_on_empty_dates_and_unprocessed(wb):
    store = seeded(wb)
    empty = parse_dates("2026-12-01", TODAY)
    rep = build_report(store, wb, empty, LONG_AGO)
    assert any("No articles for 2026-12-01" in w for w in rep.warnings)
    with store.session() as s:
        s.add(RawArticle(run_id=1, source_key="K", geography_id="GEO-001", source_type="publisher_rss", guid="g",
                         title="t", url="https://u/1", canonical_url="https://u/1"))
        s.commit()
    assert any("not processed yet" in w for w in build_report(store, wb, WIN, LONG_AGO).warnings)


def test_export_workbook_sheets_and_formatting(wb, tmp_path):
    store = seeded(wb)
    rep = build_report(store, wb, WIN, LONG_AGO)
    csv_p, xlsx_p, n = export(store, wb, tmp_path, window=WIN, report=rep)
    book = openpyxl.load_workbook(xlsx_p)
    assert book.sheetnames == ["Articles", "Review Queue", "Unmatched", "Run Report", "Problems", "Paid Calls", "Read Me"]
    arts, queue = book["Articles"], book["Review Queue"]
    assert arts.max_row - 1 == n and arts.freeze_panes == "A2" and arts.auto_filter.ref
    header = [c.value for c in arts[1]]
    for col in ["Article Title", "URL", "Source", "Published (UTC)", "Language", "Monitoring Group", "Matched Alias",
                "Entity Type", "Country", "Confidence", "Review Flag", "Collection Method"]:
        assert col in header
    flag = header.index("Review Flag")
    assert all(r[flag].value == "Yes" for r in queue.iter_rows(min_row=2))
    assert queue.max_row > 1 and book["Run Report"].max_row > 10
    assert csv_p.read_bytes().startswith(b"\xef\xbb\xbf")        # BOM so Excel shows UTF-8 correctly


def test_date_shortcuts_only_when_typed():
    assert parse_dates("yesterday", TODAY).dates == (date(2026, 12, 6),)
    assert parse_dates("today", TODAY).dates == (TODAY,)
    assert len(parse_dates("yesterday,2026-12-01", TODAY).dates) == 2


def test_purge_old_dry_run_then_delete(wb):
    store, ids, _ = run_samples(wb)
    with store.session() as s:
        old = s.get(RawArticle, ids["S01"])
        old.collected_at = datetime.utcnow() - timedelta(days=400)
        s.commit()
    dry = store.purge_older_than(365, dry_run=True)
    assert dry["articles"] == 1
    with store.session() as s:
        assert s.get(RawArticle, ids["S01"]) is not None           # dry run deletes nothing
    done = store.purge_older_than(365, dry_run=False)
    assert done["articles"] == 1 and done["tags"] >= 1
    with store.session() as s:
        assert s.get(RawArticle, ids["S01"]) is None and s.get(RawArticle, ids["S02"]) is not None


def test_old_database_is_upgraded_not_lost(tmp_path):
    f = tmp_path / "old.sqlite"
    c = sqlite3.connect(f)
    c.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, started_at DATETIME, finished_at DATETIME, note TEXT)")
    c.execute("INSERT INTO runs (id, note) VALUES (1, 'kept')")
    c.commit(); c.close()
    store = Store(f"sqlite:///{f}")
    from src.storage.db import Run
    with store.session() as s:
        r = s.get(Run, 1)
        assert r.note == "kept" and r.kind is None
    assert store.start_run("new", kind="collect", dates_label="x") == 2


def test_run_all_sequence_and_stop_on_failure(monkeypatch, wb):
    calls = []
    for name in ("run_collect", "run_process_cmd", "run_fallback_cmd", "run_export_cmd"):
        monkeypatch.setattr(cli, name, lambda w, a, n=name: calls.append((n, a.date)) or 0)
    args = argparse.Namespace(date="2026-12-05", source="x", _since_dt=None)
    assert cli.run_all_cmd(wb, args) == 0
    assert [c[0] for c in calls] == ["run_collect", "run_process_cmd", "run_fallback_cmd", "run_process_cmd", "run_export_cmd"]
    assert all(d == "2026-12-05" for _, d in calls) and args.source == "all" and args._since_dt is not None
    calls.clear()
    monkeypatch.setattr(cli, "run_collect", lambda w, a: 3)
    assert cli.run_all_cmd(wb, argparse.Namespace(date="2026-12-05", source="x", _since_dt=None)) == 3
    assert calls == []                                              # nothing after the failed step
