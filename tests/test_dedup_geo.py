from datetime import datetime, timedelta

from src.processing.dedup import DedupRecord, deduplicate, normalise_title, title_similarity
from src.processing.geo_tagger import GeoTagger

T0 = datetime(2026, 12, 1, 12)


def rec(i, title, url=None, dom="a.com", days=0, snippet=None, cos=(), lang="en"):
    return DedupRecord(id=i, canonical_url=url or f"https://{dom}/{i}", title=title, publisher_domain=dom,
                       published_at=T0 + timedelta(days=days), first_seen=T0 + timedelta(minutes=i),
                       language=lang, snippet=snippet, company_ids=frozenset(cos))


def test_exact_url_keeps_earliest_as_root():
    a, b = rec(1, "Same story here", "https://a.com/x"), rec(2, "Other title", "https://a.com/x")
    deduplicate([b, a])
    assert b.duplicate_of == 1 and b.rule == "D-002" and a.duplicate_of is None


def test_publisher_title_day_key():
    a, b = rec(1, "Big news today: Pearson!"), rec(2, "big news today Pearson")
    deduplicate([a, b])
    assert b.duplicate_of == 1 and b.rule == "D-003"


def test_fuzzy_title_window_and_language():
    t = "Pearson reports strong growth in its English testing division"
    a, b = rec(1, t, dom="a.com"), rec(2, t.replace("its", "the"), dom="b.com", days=2)
    far = rec(3, t.replace("its", "the"), dom="c.com", days=20)
    other_lang = rec(4, t.replace("its", "the"), dom="d.com", lang="fr")
    deduplicate([a, b, far, other_lang])
    assert b.duplicate_cluster_id == 1 and b.rule == "D-004" and b.duplicate_of is None
    assert far.duplicate_cluster_id == 3 and other_lang.duplicate_cluster_id == 4


def test_short_titles_not_merged():
    a, b = rec(1, "Pearson results", dom="a.com"), rec(2, "Pearson results", dom="b.com")
    deduplicate([a, b])
    assert b.duplicate_cluster_id == 2


def test_different_companies_not_merged():
    t = "{} raises English test prices again this year"
    a, b = rec(1, t.format("Pearson"), cos={"CAP-125"}), rec(2, t.format("ETS"), dom="b.com", cos={"CAP-041"})
    deduplicate([a, b])
    assert b.duplicate_cluster_id == 2


def test_syndication_story_cluster_keeps_both_records():
    lead = "Duolingo today announced new Max features that bring AI role-play to learners worldwide."
    a = rec(1, "Duolingo announces Max features", dom="a.com", snippet=lead, cos={"CAP-036"})
    b = rec(2, "Duolingo unveils Max for learners", dom="b.com", snippet=lead, cos={"CAP-036"})
    deduplicate([a, b])
    assert a.story_cluster_id == b.story_cluster_id == 1
    assert b.duplicate_cluster_id == 2  # separate record, URL retained


def test_normalise_title_strips_publisher_suffix():
    assert normalise_title("Duolingo sued by investors - Yahoo Finance") == "duolingo sued by investors"
    assert title_similarity("a b c", "c b a") == 1.0


# ---- geo -----------------------------------------------------------------------------------
def test_geo_rules(wb):
    g = GeoTagger(wb)
    assert [t.geography_id for t in g.tag("Japan expands testing").tags] == ["GEO-036"]
    # one medium signal is not enough
    o = g.tag("Exam firm grows", None, "example.com", "GEO-074")
    assert o.tags == [] and o.below_threshold[0].geography_id == "GEO-074"
    # two mediums (publisher ccTLD + feed locale) pass the 0.75 threshold
    assert [t.geography_id for t in g.tag("Exam firm grows", None, "x.co.uk", "GEO-074").tags] == ["GEO-074"]
    # origin is recorded separately from relevance
    assert g.tag("Exam firm grows", None, "x.co.jp").publisher_country == "GEO-036"
    # alias file (UK) is case-sensitive; ordinary word 'uk' elsewhere is ignored
    assert [t.geography_id for t in g.tag("UK schools adopt tests").tags] == ["GEO-074"]
    # multi-country tagging
    assert {t.geography_id for t in g.tag("Japan and China lead growth").tags} == {"GEO-036", "GEO-016"}
    # native-script place name from Country-Language Master
    assert [t.geography_id for t in g.tag("日本の英語教育").tags] == ["GEO-036"]
