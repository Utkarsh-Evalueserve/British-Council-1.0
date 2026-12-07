from datetime import date, datetime, timezone

import pytest

import main as cli
from src.collectors.official_site import collect_site, get_strategy
from src.collectors.publisher_rss import parse_publisher_feed
from src.planning.planner import PlannedFeed
from src.processing.dates import DateSelection, parse_dates
from src.processing.samples import run_samples
from src.reporting.export import build_rows, counts_by_date, export
from src.storage.db import Store
from tests.test_official_site import ART, HOME_PLAIN, LISTING, Q, SITEMAP, fx
from tests.test_publisher_rss import F

TODAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)


def test_parse_single_list_range_and_mixed():
    assert parse_dates("2026-12-05", TODAY).dates == (date(2026, 12, 5),)
    assert parse_dates("2026-12-05,2026-12-03", TODAY).dates == (date(2026, 12, 3), date(2026, 12, 5))
    assert len(parse_dates("2026-12-01..2026-12-05", TODAY).dates) == 5
    assert len(parse_dates("2026-11-30, 2026-12-01..2026-12-02", TODAY).dates) == 3


@pytest.mark.parametrize("bad", ["", "05/12/2026", "2026-13-01", "2026-12-08", "2026-12-05..2026-12-01",
                                 "2026-01-01..2026-12-05", "hello"])
def test_bad_dates_rejected(bad):
    with pytest.raises(ValueError):
        parse_dates(bad, TODAY)


def test_contains_is_exact_utc_and_excludes_undated():
    sel = parse_dates("2026-12-05", TODAY)
    assert sel.contains(datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc))
    assert sel.contains(datetime(2026, 12, 5, 23, 59, tzinfo=timezone.utc))
    assert not sel.contains(datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc))
    assert not sel.contains(datetime(2026, 12, 4, 23, 59, tzinfo=timezone.utc))
    assert not sel.contains(None)
    # timezone-aware non-UTC times are converted: 2026-12-06 01:00 +05:00 is 2026-12-05 20:00 UTC
    from datetime import timedelta
    assert sel.contains(datetime(2026, 12, 6, 1, 0, tzinfo=timezone(timedelta(hours=5))))
    assert parse_dates("2026-12-01..2026-12-03", TODAY).label() == "2026-12-01_to_2026-12-03"


FEED = b"""<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>On the day</title><link>https://p.example.com/a</link><pubDate>Sat, 05 Dec 2026 10:00:00 GMT</pubDate></item>
<item><title>Day before</title><link>https://p.example.com/b</link><pubDate>Fri, 04 Dec 2026 23:00:00 GMT</pubDate></item>
<item><title>Day after</title><link>https://p.example.com/c</link><pubDate>Sun, 06 Dec 2026 00:30:00 GMT</pubDate></item>
<item><title>Undated</title><link>https://p.example.com/d</link></item></channel></rss>"""


def test_feed_keeps_only_exact_dates_and_ignores_lookback():
    sel = parse_dates("2026-12-05", TODAY)
    items, dropped = parse_publisher_feed(FEED, F, 1, 100, now=NOW, window=sel)
    assert [i.title for i in items] == ["On the day"] and dropped == 3
    old = parse_dates("2026-12-04", TODAY)
    f2 = PlannedFeed(**{**F.__dict__, "lookback_days": 1})
    assert [i.title for i in parse_publisher_feed(FEED, f2, 1, 100, now=NOW, window=old)[0]] == ["Day before"]


def test_official_sitemap_with_dates_uses_exact_window():
    store = Store("sqlite:///:memory:")
    f, _ = fx({"https://co.example.com/": b"<html></html>", "https://co.example.com/sitemap.xml": SITEMAP,
               "https://co.example.com/news/new-thing": ART})
    st = get_strategy(f, store, Q)
    hit, _ = collect_site(f, Q, st, store, 1, 50, now=NOW, window=parse_dates("2026-12-04", TODAY))
    assert len(hit) == 1 and hit[0].published_at.date().isoformat() == "2026-12-04"   # JSON-LD date
    miss, dropped = collect_site(f, Q, st, store, 1, 50, now=NOW, window=parse_dates("2026-12-02", TODAY))
    assert miss == [] and dropped >= 1


def test_official_collection_with_dates_ignores_cadence(wb):
    from src.collectors.official_site import collect_official_sites
    store = Store("sqlite:///:memory:")
    f, sess = fx({"https://co.example.com/": HOME_PLAIN, "https://co.example.com/press": LISTING})
    collect_official_sites([Q], f, store, store.start_run(), 100)
    again = collect_official_sites([Q], f, store, store.start_run(), 100)
    assert again.queries_attempted == 0                       # normal run respects cadence
    dated = collect_official_sites([Q], f, store, store.start_run(), 100, window=parse_dates("2026-12-05", TODAY))
    assert dated.queries_attempted == 1                       # explicit dates always fetch


def test_export_exact_dates(wb, tmp_path):
    store, ids, _ = run_samples(wb)
    sel = parse_dates("2026-12-04", TODAY)
    df = build_rows(store, wb, window=sel)
    assert len(df) and (df["Published (UTC)"].dt.date == date(2026, 12, 4)).all()
    other = build_rows(store, wb, window=parse_dates("2026-12-01", TODAY))
    assert other.empty
    two = parse_dates("2026-12-04,2026-12-05", TODAY)
    counts = counts_by_date(build_rows(store, wb, window=two), two)
    assert set(counts) == {"2026-12-04", "2026-12-05"} and all(v > 0 for v in counts.values())
    csv_p, xlsx_p, n = export(store, wb, tmp_path, window=sel)
    assert csv_p.name == "news_2026-12-04.csv" and n == len(df)


def test_cli_asks_or_stops_never_defaults(monkeypatch, capsys):
    import argparse
    ns = argparse.Namespace(date=None)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    assert cli.resolve_dates(ns) is None
    assert "--date" in capsys.readouterr().err
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "2026-12-01..2026-12-02")
    assert len(cli.resolve_dates(ns).dates) == 2
    monkeypatch.setattr("builtins.input", lambda prompt="": "nonsense")
    assert cli.resolve_dates(ns) is None
    assert cli.resolve_dates(argparse.Namespace(date="2099-01-01")) is None   # future date refused


def test_collect_without_date_does_not_run(monkeypatch, capsys, workbook_path):
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    # real workbook still has the placeholder UA, so edit-free check: patch the UA guard open
    from src.loader import runtime_config as rc
    monkeypatch.setattr(rc.RuntimeConfig, "user_agent_is_placeholder", property(lambda self: False))
    rc_ = cli.main(["--workbook", str(workbook_path), "--collect", "--db", "sqlite:///:memory:"])
    assert rc_ == 2 and "--date" in capsys.readouterr().err
