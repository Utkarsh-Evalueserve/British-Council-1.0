"""Sample-article tests: every row in samples/sample_articles.csv states its expected outcome."""
import pytest

from src.processing.samples import describe, load_samples, run_samples


@pytest.fixture(scope="module")
def outcome(wb):
    store, ids, stats = run_samples(wb)
    return {d["sample_id"]: d for d in describe(store, ids)}, stats, store, ids


SAMPLES = load_samples()


def _set(v):
    return sorted(x for x in v.split(";") if x)


@pytest.mark.parametrize("row", SAMPLES, ids=[r["sample_id"] for r in SAMPLES])
def test_sample_expectations(outcome, row):
    d = outcome[0][row["sample_id"]]
    assert d["accepted"] == _set(row["expect_accepted"]), d["tags"]
    assert d["review"] == _set(row["expect_review"]), d["tags"]
    assert d["geo"] == _set(row["expect_geo"])
    assert (d["duplicate_of"] or "") == row["expect_duplicate_of"]
    assert (d["cluster"] if d["cluster"] != row["sample_id"] else "") == row["expect_cluster_root"]
    if row["expect_story_with"]:
        assert d["story"] == row["expect_story_with"]


def test_cross_company_template_not_merged(outcome):
    d = outcome[0]
    assert d["D11"]["cluster"] == "D11" and d["D10"]["cluster"] == "D10"


def test_short_titles_never_auto_merged(outcome):
    assert outcome[0]["D07"]["cluster"] == "D07"


def test_summary_counts(outcome):
    stats = outcome[1]
    assert stats.articles_processed == len(SAMPLES)
    assert stats.exact_duplicates == 2 and stats.near_duplicates == 1


def test_processing_is_idempotent(wb, outcome):
    from src.processing.entity_tagger import EntityTagger
    from src.processing.geo_tagger import GeoTagger
    from src.processing.pipeline import process_articles
    _, _, store, _ = outcome
    again = process_articles(store, EntityTagger(wb), GeoTagger(wb))
    assert again.articles_processed == 0  # nothing new to tag, no duplicate tag rows
