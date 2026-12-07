from dataclasses import replace

import pytest

from src.processing.entity_tagger import EntityTagger


@pytest.fixture(scope="module")
def tagger(wb):
    return EntityTagger(wb)


def ids(o, status="accepted"):
    return sorted(m.company_id for m in o.matches if m.status == status)


def test_pearson_pte_versant_rollup(tagger):
    for title in ["Pearson Test of English results", "Versant English test expands",
                  "Mondly relaunches", "Pearson PTE Academic update"]:
        assert ids(tagger.tag(title)) == ["CAP-125"], title


def test_ets_toefl_toeic_rollup(tagger):
    m = tagger.tag("TOEIC Listening and Reading changes").matches[0]
    assert m.company_id == "CAP-041" and m.relationship_type == "HAS_PRODUCT"
    assert m.entity_type.startswith("Product")


def test_unrelated_text_untagged(tagger):
    assert tagger.tag("Local bakery wins award").matches == []


def test_word_boundaries(tagger):
    assert tagger.tag("Pearsonville council meets").matches == []


def test_ambiguous_requires_context_and_case(tagger):
    assert ids(tagger.tag("Congress must act now")) == [] and not tagger.tag("Congress must act now").matches
    o = tagger.tag("EU ETS permit prices")
    assert ids(o) == [] and ids(o, "needs_review") == ["CAP-041"]
    assert o.matches[0].review_flag and o.matches[0].confidence < 0.75
    assert ids(tagger.tag("ETS updates TOEFL scoring")) == ["CAP-041"]


def test_official_domain_counts_as_context(tagger):
    assert ids(tagger.tag("ACT announces new leadership", None, "act.org")) == ["CAP-003"]


def test_title_preferred_over_snippet(tagger):
    t = tagger.tag("Weekly roundup", "Duolingo adds a course")
    assert t.matches[0].matched_in == "snippet" and t.matches[0].confidence < 1.0
    assert tagger.tag("Duolingo adds a course", "roundup").matches[0].confidence == 1.0


def test_multi_company_single_article(tagger):
    assert ids(tagger.tag("Duolingo and Pearson partner on testing")) == ["CAP-036", "CAP-125"]


def test_local_name_native_script(tagger):
    m = tagger.tag("ベネッセコーポレーションが発表").matches[0]
    assert m.company_id == "CAP-018" and m.local_name_id and m.relationship_type == "LOCAL_NAME"


def test_shared_alias_reviewed_for_secondary_group(tagger):
    o = tagger.tag("British Council opens centre")
    assert ids(o) == ["CAP-019"] and "CAP-071" in ids(o, "needs_review")


def test_exclusion_terms_reject_without_context(wb):
    cm = wb["Company Master"].copy()
    cm["Exclusion Terms"] = None
    cm.loc[cm["Company ID"] == "CAP-125", "Exclusion Terms"] = "statistician"
    t = EntityTagger(replace(wb, sheets={**wb.sheets, "Company Master": cm}))
    o = t.tag("Karl Pearson the statistician honoured")
    assert o.matches == [] and o.rejected[0].reason == "exclusion_term:statistician"
    # strong positive context (a product of the same group) overrides the exclusion
    assert ids(t.tag("Pearson PTE and the statistician Q&A")) == ["CAP-125"]


def test_company_context_terms_column(wb):
    cm = wb["Company Master"].copy()
    cm["Context Terms"] = None
    cm.loc[cm["Company ID"] == "CAP-003", "Context Terms"] = "college readiness"
    t = EntityTagger(replace(wb, sheets={**wb.sheets, "Company Master": cm}), context_terms=set())
    assert ids(t.tag("ACT and college readiness gap")) == ["CAP-003"]
    assert ids(t.tag("ACT government budget"), "needs_review") == ["CAP-003"]


def test_overlapping_aliases_all_detected(tagger):
    """'Versant' sits inside 'Versant by Pearson'; both must be seen (regression)."""
    m = tagger.tag("Versant by Pearson launches new test").matches[0]
    assert m.matched_alias == "Versant by Pearson" and "Versant" in m.also_matched
