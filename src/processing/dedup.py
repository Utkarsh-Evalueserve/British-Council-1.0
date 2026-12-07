"""Deduplication (D-001..D-007). Pure functions over lightweight records.

Active here: D-001 URL canonicalisation (in normalise.py), D-002 exact canonical URL,
D-003 publisher+title+day, D-004 fuzzy title, D-006 syndication (title+lead+entities).
NOT active: D-005 (needs article body text, which we deliberately do not collect) and
D-007 (cross-language links need machine translation for candidate generation).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from difflib import SequenceMatcher

from .text import normalise, primary_language

SHORT_TITLE_CHARS = 35        # D-004: don't auto-merge titles shorter than this
D004_WINDOW = timedelta(days=7)
D006_WINDOW = timedelta(days=14)
D006_THRESHOLD = 0.88
LEAD_CHARS = 150
LEAD_MIN_CHARS = 40           # D-006: a lead shorter than this is not evidence of syndication

_SUFFIX = re.compile(r"\s+[-|–—]\s+[^-|–—]{2,40}$")


@dataclass
class DedupRecord:
    """Minimal article view needed for dedup. ``id`` orders earliest-seen first."""
    id: int
    canonical_url: str
    title: str
    publisher_domain: str | None
    published_at: datetime | None
    first_seen: datetime
    language: str | None = None
    snippet: str | None = None
    company_ids: frozenset[str] = frozenset()
    # outputs
    duplicate_of: int | None = None
    duplicate_cluster_id: int | None = None
    story_cluster_id: int | None = None
    rule: str | None = None
    norm_title: str = field(default="", repr=False)


def normalise_title(title: str, publisher_suffix: bool = True) -> str:
    """NFKC, casefold, punctuation stripped, trailing ' - Publisher' boilerplate removed."""
    t = _SUFFIX.sub("", title.strip()) if publisher_suffix else title
    return normalise(t)


def title_similarity(a: str, b: str) -> float:
    """Token-sort ratio on normalised titles (0..1)."""
    ta, tb = " ".join(sorted(a.split())), " ".join(sorted(b.split()))
    return SequenceMatcher(None, ta, tb).ratio() if ta and tb else 0.0


def _within(a: DedupRecord, b: DedupRecord, window: timedelta) -> bool:
    da, db = a.published_at or a.first_seen, b.published_at or b.first_seen
    return abs(da - db) <= window


def _same_lang(a: DedupRecord, b: DedupRecord) -> bool:
    la, lb = primary_language(a.language), primary_language(b.language)
    return la is None or lb is None or la == lb


def deduplicate(records: list[DedupRecord], fuzzy_threshold: float = 0.92) -> list[DedupRecord]:
    """Assign duplicate_of / duplicate_cluster_id / story_cluster_id in place.

    The earliest-seen record is each cluster's root. Exact duplicates (D-002/D-003) get
    ``duplicate_of``; near duplicates (D-004) join the root's ``duplicate_cluster_id``;
    syndicated copies (D-006) share a ``story_cluster_id`` but remain separate records
    so every source URL is retained.
    """
    ordered = sorted(records, key=lambda r: (r.first_seen, r.id))
    by_url: dict[str, DedupRecord] = {}
    by_key: dict[tuple, DedupRecord] = {}
    roots: list[DedupRecord] = []
    for r in ordered:
        r.norm_title = normalise_title(r.title)
        r.duplicate_cluster_id = r.id
        day = (r.published_at or r.first_seen).date()
        key = (r.publisher_domain, r.norm_title, day)
        root = by_url.get(r.canonical_url)
        rule = "D-002"
        if root is None and r.publisher_domain and r.norm_title and len(r.norm_title) >= 5:
            root, rule = by_key.get(key), "D-003"
        if root is not None:
            r.duplicate_of, r.duplicate_cluster_id, r.rule = root.id, root.duplicate_cluster_id, rule
            continue
        by_url[r.canonical_url] = r
        by_key.setdefault(key, r)
        near = None
        if len(r.title) >= SHORT_TITLE_CHARS:
            for c in roots:
                if len(c.title) >= SHORT_TITLE_CHARS and _within(r, c, D004_WINDOW) and _same_lang(r, c) \
                        and _companies_compatible(r, c) and title_similarity(r.norm_title, c.norm_title) >= fuzzy_threshold:
                    near = c
                    break
        if near is not None:
            r.duplicate_cluster_id, r.rule = near.duplicate_cluster_id, "D-004"
            continue
        roots.append(r)
    _syndication(roots)
    for r in ordered:  # members inherit the story cluster of their root
        if r.duplicate_cluster_id != r.id and r.story_cluster_id is None:
            root = next((x for x in roots if x.id == r.duplicate_cluster_id), None)
            r.story_cluster_id = root.story_cluster_id if root else None
    return records


def _companies_compatible(a: DedupRecord, b: DedupRecord) -> bool:
    """Articles tagged to different companies are different stories, even with a shared title template."""
    return not (a.company_ids and b.company_ids and not (a.company_ids & b.company_ids))


def _lead_text(r: DedupRecord) -> str:
    return normalise((r.snippet or "")[:LEAD_CHARS])


def _syndication(roots: list[DedupRecord]) -> None:
    """D-006: cluster copies with the same lead and company event (>= 0.88 within 14 days)."""
    for i, a in enumerate(roots):
        for b in roots[:i]:
            if a.publisher_domain == b.publisher_domain or not _within(a, b, D006_WINDOW):
                continue
            if not _companies_compatible(a, b):
                continue
            la, lb = _lead_text(a), _lead_text(b)
            if len(la) < LEAD_MIN_CHARS or len(lb) < LEAD_MIN_CHARS:
                continue  # lead evidence required: titles alone are handled by D-004
            if not (a.company_ids and b.company_ids) and title_similarity(a.norm_title, b.norm_title) < 0.5:
                continue  # untagged copies need a related title as the "same event" evidence
            if title_similarity(la, lb) >= D006_THRESHOLD:
                cid = b.story_cluster_id or b.id
                b.story_cluster_id = cid
                a.story_cluster_id = cid
                break
