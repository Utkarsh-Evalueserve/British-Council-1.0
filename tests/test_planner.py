from src.planning.planner import build_plan


def test_full_plan_counts(wb):
    plan = build_plan(wb)
    assert len(plan.queries) == 480
    assert {q.source_type for q in plan.queries} == {"google_news_rss", "official_site"}
    assert plan.parallel_calls_estimate == 0


def test_priority_ordering(wb):
    order = {"High": 0, "Medium": 1, "Low": 2}
    ps = [order[q.priority] for q in build_plan(wb).queries]
    assert ps == sorted(ps)


def test_disabled_rows_never_planned(wb):
    enabled = set(wb["Search Configuration"].query("`Enabled by Default?` == 'Yes'")["Config ID"])
    assert {q.config_id for q in build_plan(wb).queries} <= enabled


def test_subset_by_group_and_country(wb):
    plan = build_plan(wb, groups="CAP-001", countries="GEO-001")
    assert plan.queries and all(q.company_id == "CAP-001" for q in plan.queries)
    assert all(q.geography_id == "GEO-001" for q in plan.queries)


def test_parallel_estimate_respects_cap(wb):
    from dataclasses import replace
    from src.loader.runtime_config import RuntimeConfig
    vals = dict(wb.runtime.values, PARALLEL_AI_ENABLED=True, MAX_PARALLEL_REQUESTS_PER_DAY=5)
    wb2 = replace(wb, runtime=RuntimeConfig(vals))
    # rows are disabled in the workbook, so even when enabled globally the estimate is 0
    assert build_plan(wb2).parallel_calls_estimate == 0
