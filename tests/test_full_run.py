import argparse
from datetime import date

import pytest

import main as cli
from src.collectors.parallel_fallback import ParallelClient, fallback_blocked_reason, parse_results, run_fallback
from src.planning.planner import full_parallel_rows
from src.processing.dates import parse_dates
from src.processing.entity_tagger import EntityTagger
from src.processing.geo_tagger import GeoTagger
from src.processing.pipeline import process_articles
from src.storage.db import ArticleTag, PaidCall, Store
from tests.test_parallel_fallback import ENV, KEY, FakeClient, enabled

WIN = parse_dates("2026-12-05", date(2026, 12, 7))


def test_full_rows_cover_every_active_company_regardless_of_enabled_flag(wb):
    rows = full_parallel_rows(wb)
    assert len(rows) == 182 and {r.geography_id for r in rows} == {"GEO-001"}
    assert len({r.company_id for r in rows}) == 182
    assert [r.priority for r in rows] == sorted((r.priority for r in rows), key=lambda p: {"High": 0, "Medium": 1, "Low": 2}[p])
    assert [r.company_id for r in full_parallel_rows(wb, "CAP-036,Pearson")] == ["CAP-036", "CAP-125"]


def result(url, title, excerpt, d="2026-12-05"):
    return {"url": url, "title": title, "publish_date": d, "excerpts": [excerpt]}


def test_search_results_are_attributed_only_when_the_company_is_really_mentioned(wb):
    rows = {r.company_id: r for r in full_parallel_rows(wb)}
    data = {"results": [
        result("https://news.example.com/1", "Language app shares jump", "Duolingo said on Friday that daily users rose"),
        result("https://news.example.com/2", "Unrelated market wrap", "Stocks were flat on Friday as investors waited"),
    ]}
    arts = parse_results(data, rows["CAP-036"], 1, WIN, EntityTagger(wb))
    assert [(a.url[-1], a.company_id) for a in arts] == [("1", "CAP-036"), ("2", None)]   # no forced match


def test_full_run_ignores_disabled_switch_and_triggers_but_keeps_cap_and_log(wb, tmp_path):
    store = Store("sqlite:///:memory:")
    rows = full_parallel_rows(wb, "CAP-036,CAP-125,CAP-041")
    client = FakeClient([(200, {"search_id": "s1", "results": [result("https://n.example.com/a", "Duolingo adds courses", "Duolingo today")]}, None)])
    assert wb.runtime["PARALLEL_AI_ENABLED"] is False
    st = run_fallback(wb, store, rows, WIN, 1, client, env=ENV, kill_file=tmp_path / "none", csv_path=tmp_path / "p.csv",
                      tagger=EntityTagger(wb), all_companies=True)
    assert st.calls_made == 3 and st.triggered_rows == 3                      # no trigger needed
    with store.session() as s:
        calls = s.query(PaidCall).all()
        assert {c.reason for c in calls} == {"full_run:all_companies"}
    # cap still applies
    store2 = Store("sqlite:///:memory:")
    w2 = enabled(wb, cap=2)
    st2 = run_fallback(w2, store2, rows, WIN, 1, FakeClient(), env=ENV, kill_file=tmp_path / "none", csv_path=None, all_companies=True)
    assert st2.calls_made == 2 and st2.skipped_cap == 1
    # kill switch still wins
    st3 = run_fallback(wb, store2, rows, WIN, 1, FakeClient(), env=ENV, no_paid=True, kill_file=tmp_path / "none", all_companies=True)
    assert st3.calls_made == 0 and "kill switch" in st3.stopped_reason


def test_attributed_search_result_is_tagged_and_exported(wb, tmp_path):
    store = Store("sqlite:///:memory:")
    rows = full_parallel_rows(wb, "CAP-036")
    data = {"search_id": "s", "results": [result("https://n.example.com/a", "Duolingo adds new courses", "Duolingo today announced")]}
    run_fallback(wb, store, rows, WIN, 1, FakeClient([(200, data, None)]), env=ENV, kill_file=tmp_path / "none",
                 csv_path=None, tagger=EntityTagger(wb), all_companies=True)
    process_articles(store, EntityTagger(wb), GeoTagger(wb))
    from src.reporting.export import build_rows
    df = build_rows(store, wb, window=WIN)
    assert len(df) == 1 and df.iloc[0]["Company ID"] == "CAP-036" and df.iloc[0]["Collection Method"] == "paid"
    assert df.iloc[0]["Matched Alias"] == "Duolingo"


def test_full_cmd_refuses_without_key_and_asks_before_spending(wb, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("PARALLEL_API_KEY", raising=False)
    from src.loader import runtime_config as rc
    monkeypatch.setattr(rc.RuntimeConfig, "user_agent_is_placeholder", property(lambda self: False))
    args = argparse.Namespace(date="2026-12-05", no_paid=False, max_paid=0, yes=False, groups=None, countries=None,
                              db="sqlite:///:memory:", source="x", _since_dt=None)
    assert cli.run_full_cmd(wb, args) == 3 and "PARALLEL_API_KEY is missing" in capsys.readouterr().err
    monkeypatch.setenv("PARALLEL_API_KEY", KEY)
    monkeypatch.setattr("builtins.input", lambda p="": "n")
    assert cli.run_full_cmd(wb, args) == 0
    out = capsys.readouterr().out
    assert "FULL RUN PLAN" in out and "182 companies" in out and "Cancelled" in out
    assert "only 100 of 182" in out and "--max-paid 182" in out                  # cap shortfall is explained
