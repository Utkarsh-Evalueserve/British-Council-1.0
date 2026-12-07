import json
import logging
from dataclasses import replace
from datetime import date

import pytest

from src.collectors.parallel_fallback import (ParallelClient, build_request, evaluate_triggers,
                                              fallback_blocked_reason, parse_results, query_terms, run_fallback)
from src.loader.runtime_config import RuntimeConfig
from src.planning.planner import build_plan
from src.processing.dates import parse_dates
from src.processing.samples import run_samples
from src.storage.db import FetchLog, PaidCall, RawArticle, Store

KEY = "test-key-SECRET-123"
ENV = {"PARALLEL_API_KEY": KEY}
WIN = parse_dates("2026-12-05", date(2026, 12, 7))
COMPANIES = ["CAP-001", "CAP-002", "CAP-003"]


def enabled(wb, cap=100, mode="fast", companies=COMPANIES):
    sc = wb["Search Configuration"].copy()
    mask = (sc["Source Type"] == "parallel_ai_fallback") & sc["Company ID"].isin(companies)
    sc.loc[mask, "Enabled by Default?"] = "Yes"
    vals = dict(wb.runtime.values, PARALLEL_AI_ENABLED=True, MAX_PARALLEL_REQUESTS_PER_DAY=cap,
                PARALLEL_CREDIT_MODE=mode)
    return replace(wb, sheets={**wb.sheets, "Search Configuration": sc}, runtime=RuntimeConfig(vals))


class FakeClient:
    def __init__(self, responses=None, on_call=None):
        self.bodies, self.responses, self.on_call = [], list(responses or []), on_call

    def search(self, body):
        self.bodies.append(body)
        if self.on_call:
            self.on_call()
        if self.responses:
            return self.responses.pop(0)
        return 200, {"search_id": "search_1", "results": [], "usage": [{"name": "sku_search", "count": 1}]}, None


OK_RESULTS = {"search_id": "search_abc", "usage": [{"name": "sku_search", "count": 1}], "results": [
    {"url": "https://news.example.com/a?utm_source=x", "title": "ABA English raises funding", "publish_date": "2026-12-05",
     "excerpts": ["x" * 900]},
    {"url": "https://news.example.com/old", "title": "Old", "publish_date": "2026-11-01", "excerpts": ["old"]},
    {"url": "https://news.example.com/undated", "title": "No date", "publish_date": None, "excerpts": ["n"]}]}


def failed(store, cid="CAP-001", cfg="SC-0002", outcome="robots_disallowed"):
    store.add_fetch_log(FetchLog(run_id=store.start_run(), config_id=cfg, company_id=cid,
                                 geography_id="GEO-001", url="https://x", outcome=outcome))


def go(wb, store, client, cap=100, env=ENV, **kw):
    w = enabled(wb, cap)
    rows = build_plan(w).fallback
    return run_fallback(w, store, rows, WIN, store.start_run(), client, env=env,
                        kill_file=kw.pop("kill_file", None) or __import__("pathlib").Path("/nonexistent/kill"),
                        csv_path=kw.pop("csv_path", None), **kw), rows


# ---------------------------------------------------------------- off by default / pre-flight
def test_disabled_by_default_and_never_called(wb):
    assert "PARALLEL_AI_ENABLED is false" in fallback_blocked_reason(wb, ENV)
    assert build_plan(wb).fallback == []
    store, client = Store("sqlite:///:memory:"), FakeClient()
    failed(store)
    st = run_fallback(wb, store, [], WIN, 1, client, env=ENV)
    assert client.bodies == [] and st.calls_made == 0


def test_preflight_missing_key_bad_mode_kill_switch(wb, tmp_path):
    w = enabled(wb)
    assert fallback_blocked_reason(w, ENV, kill_file=tmp_path / "none") is None
    assert "PARALLEL_API_KEY is missing" in fallback_blocked_reason(w, {}, kill_file=tmp_path / "none")
    assert "not one of" in fallback_blocked_reason(enabled(wb, mode="turbo-max"), ENV, kill_file=tmp_path / "none")
    assert "kill switch" in fallback_blocked_reason(w, {**ENV, "PARALLEL_KILL_SWITCH": "1"}, kill_file=tmp_path / "none")
    assert "--no-paid" in fallback_blocked_reason(w, ENV, no_paid=True, kill_file=tmp_path / "none")
    (tmp_path / "off").write_text("x")
    assert "kill file" in fallback_blocked_reason(w, ENV, kill_file=tmp_path / "off")


# ---------------------------------------------------------------- request shape (per official API reference)
def test_query_terms_from_boolean_query():
    assert query_terms('("ABA English" OR "English Worldwide, S.L.")', "X") == \
        ["ABA English news", "English Worldwide, S.L. news"]
    assert query_terms(None, "Acme") == ["Acme news"]
    assert len(query_terms('"a" OR "b" OR "c" OR "d"', "X")) == 3


def test_request_body_matches_api_contract(wb):
    w = enabled(wb)
    rows = {r.company_id: r for r in build_plan(w).fallback}
    body = build_request(rows["CAP-001"], w, "FAST", WIN)
    assert set(body) <= {"objective", "search_queries", "mode", "advanced_settings"}
    assert body["mode"] == "fast" and 1 <= len(body["search_queries"]) <= 3
    assert all(len(q.split()) <= 6 for q in body["search_queries"])
    assert body["objective"] not in body["search_queries"] and "2026-12-05" in body["objective"]
    adv = body["advanced_settings"]                    # these fields must NOT be top-level (API returns 422)
    assert adv["max_results"] <= 10 and adv["source_policy"] == {"after_date": "2026-12-05"}
    assert "max_results" not in body and "source_policy" not in body
    assert "location" not in adv                       # Global row: no geo restriction
    assert KEY not in json.dumps(body)


def test_location_is_lowercase_iso_for_country_rows(wb):
    sc = wb["Search Configuration"].copy()
    uk = sc[(sc["Source Type"] == "parallel_ai_fallback") & (sc["Geography ID"] == "GEO-001")].iloc[0].copy()
    from src.planning.planner import PlannedQuery
    row = PlannedQuery("SC-X", uk["Company ID"], "Co", "GEO-074", "United Kingdom", "parallel_ai_fallback",
                       "Low", 168, 7, 20, '"Co"', None, "en")
    assert build_request(row, wb, "fast", WIN)["advanced_settings"]["location"] == "gb"


def test_client_sends_key_in_header_only_and_hides_it_on_error():
    class S:
        def __init__(self, r):
            self.r, self.sent = r, None

        def post(self, url, json=None, timeout=None, headers=None):
            self.sent = (url, json, headers)
            return self.r

    class R:
        def __init__(self, code, data):
            self.status_code, self._d = code, data

        def json(self):
            return self._d

    ok = S(R(200, {"results": [], "search_id": "s"}))
    c = ParallelClient(KEY, "UA/1", 5, session=ok)
    assert c.search({"search_queries": ["a"]})[0] == 200
    url, body, hdr = ok.sent
    assert url == "https://api.parallel.ai/v1/search" and hdr["x-api-key"] == KEY and KEY not in json.dumps(body)
    bad = ParallelClient(KEY, "UA/1", 5, session=S(R(401, {"code": 16, "message": "Invalid API key (C.1)"})))
    status, data, err = bad.search({})
    assert status == 401 and data is None and KEY not in err
    r422 = ParallelClient(KEY, "UA/1", 5, session=S(R(422, {"type": "error", "error": {"ref_id": "r", "message": "Request validation error"}})))
    assert "validation" in r422.search({})[2]


# ---------------------------------------------------------------- triggers
def test_no_trigger_no_call(wb):
    store, client = Store("sqlite:///:memory:"), FakeClient()
    st, _ = go(wb, store, client)
    assert st.eligible_rows == 3 and st.triggered_rows == 0 and client.bodies == []


def test_failed_trigger_calls_only_that_company_and_logs(wb, tmp_path, caplog):
    store, client = Store("sqlite:///:memory:"), FakeClient([(200, OK_RESULTS, None)])
    failed(store, "CAP-002", "SC-0005", "access_restricted")
    caplog.set_level(logging.DEBUG)
    st, _ = go(wb, store, client, csv_path=tmp_path / "paid.csv")
    assert st.triggered_rows == 1 and st.calls_made == 1 and len(client.bodies) == 1
    with store.session() as s:
        call = s.query(PaidCall).one()
        assert call.company_id == "CAP-002" and call.status == "ok" and call.result_count == 3
        assert "access_restricted" in call.reason and call.search_id == "search_abc" and call.query
        arts = s.query(RawArticle).all()
    assert len(arts) == 1                                           # exact-date filter drops old + undated
    a = arts[0]
    assert a.source_type == "parallel_ai_fallback" and a.collection_method == "paid" and a.company_id is None
    assert a.published_at.date().isoformat() == "2026-12-05" and len(a.snippet) <= 300
    text = (tmp_path / "paid.csv").read_text(encoding="utf-8-sig")
    assert "CAP-002" in text and "timestamp_utc" in text
    assert KEY not in text and KEY not in caplog.text                # key never logged anywhere


def test_ambiguous_and_zero_triggers(wb):
    store, ids, _ = run_samples(wb)
    r = evaluate_triggers(store, {"CAP-041", "CAP-125", "CAP-001"}, WIN)
    assert r["CAP-041"] == ["ambiguity_unresolved"] and "CAP-001" not in r
    z = evaluate_triggers(store, {"CAP-125", "CAP-001"}, WIN, ("zero",))
    assert "CAP-001" in z and "CAP-125" not in z                      # CAP-125 has tagged articles that day
    assert "CAP-001" not in evaluate_triggers(store, {"CAP-001"}, WIN)   # zero is opt-in, not default


# ---------------------------------------------------------------- cap
def test_daily_cap_enforced_and_persists_across_runs(wb):
    store = Store("sqlite:///:memory:")
    for cid, cfg in zip(COMPANIES, ("SC-0002", "SC-0005", "SC-0008")):
        failed(store, cid, cfg, "error")
    c1 = FakeClient()
    st, _ = go(wb, store, c1, cap=2)
    assert st.calls_made == 2 and st.skipped_cap == 1 and "cap" in st.stopped_reason
    assert store.paid_calls_today() == 2
    c2 = FakeClient()
    st2, _ = go(wb, store, c2, cap=2)                                   # same day, new run: nothing left
    assert st2.calls_made == 0 and c2.bodies == []


def test_failed_calls_count_toward_cap(wb):
    store = Store("sqlite:///:memory:")
    for cid, cfg in zip(COMPANIES, ("SC-0002", "SC-0005", "SC-0008")):
        failed(store, cid, cfg, "error")
    st, _ = go(wb, store, FakeClient([(500, None, "HTTP 500"), (500, None, "HTTP 500"), (500, None, "HTTP 500")]), cap=2)
    assert st.calls_made == 2 and store.paid_calls_today() == 2 and st.calls_failed == 2


# ---------------------------------------------------------------- kill switches / breakers
def test_kill_switches_block_all_calls(wb, tmp_path):
    store = Store("sqlite:///:memory:")
    failed(store)
    for kw in ({"env": {**ENV, "PARALLEL_KILL_SWITCH": "true"}}, {"no_paid": True}):
        c = FakeClient()
        st, _ = go(wb, store, c, **kw)
        assert c.bodies == [] and "kill switch" in st.stopped_reason
    (tmp_path / "off").write_text("x")
    c = FakeClient()
    st, _ = go(wb, store, c, kill_file=tmp_path / "off")
    assert c.bodies == [] and "kill switch" in st.stopped_reason


def test_kill_switch_flipped_mid_run_stops_next_call(wb):
    store, env = Store("sqlite:///:memory:"), dict(ENV)
    for cid, cfg in zip(COMPANIES, ("SC-0002", "SC-0005", "SC-0008")):
        failed(store, cid, cfg, "error")
    c = FakeClient(on_call=lambda: env.__setitem__("PARALLEL_KILL_SWITCH", "1"))
    st, _ = go(wb, store, c, env=env)
    assert st.calls_made == 1 and "kill switch" in st.stopped_reason


def test_bad_key_stops_run_after_first_call(wb):
    store = Store("sqlite:///:memory:")
    for cid, cfg in zip(COMPANIES, ("SC-0002", "SC-0005", "SC-0008")):
        failed(store, cid, cfg, "error")
    c = FakeClient([(401, None, "HTTP 401 Invalid API key (C.1)")])
    st, _ = go(wb, store, c)
    assert st.calls_made == 1 and "rejected the key" in st.stopped_reason and KEY not in str(st.messages)


def test_three_consecutive_errors_stop_run(wb):
    store = Store("sqlite:///:memory:")
    w = enabled(wb, companies=["CAP-001", "CAP-002", "CAP-003", "CAP-004"])
    rows = build_plan(w).fallback
    for r in rows:
        failed(store, r.company_id, "SC-" + r.company_id, "error")
    c = FakeClient([(500, None, "HTTP 500")] * 4)
    st = run_fallback(w, store, rows, WIN, 1, c, env=ENV, kill_file=__import__("pathlib").Path("/x/none"), csv_path=None)
    assert st.calls_made == 3 and "3 consecutive" in st.stopped_reason


def test_one_call_per_company_geography(wb):
    store = Store("sqlite:///:memory:")
    failed(store)
    w = enabled(wb, companies=["CAP-001"])
    rows = build_plan(w).fallback
    st = run_fallback(w, store, rows + rows, WIN, 1, FakeClient(), env=ENV,
                      kill_file=__import__("pathlib").Path("/x/none"), csv_path=None)
    assert st.calls_made == 1


def test_parse_results_exact_dates_only():
    from src.planning.planner import PlannedQuery
    row = PlannedQuery("SC-0003", "CAP-001", "ABA", "GEO-001", "Global", "parallel_ai_fallback", "Low", 168, 7, 20, None, None, "en")
    arts = parse_results(OK_RESULTS, row, 1, WIN)
    assert [a.url for a in arts] == ["https://news.example.com/a?utm_source=x"]
    assert arts[0].canonical_url == "https://news.example.com/a"
