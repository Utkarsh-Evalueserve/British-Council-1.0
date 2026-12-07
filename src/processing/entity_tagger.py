"""Entity tagging (T-001..T-005): match title/snippet to monitoring groups.

All aliases come from the workbook (Company Master, Entity Relationships, Local Names).
Matching is conservative: ambiguous aliases need context (T-003) and uncertain matches
are flagged for review, never forced.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import pandas as pd

from src.loader.workbook import Workbook
from .text import is_latin_only, is_unspaced_script, normalise

log = logging.getLogger(__name__)

REVIEW_THRESHOLD = 0.75  # below this confidence a tag is flagged for review
ALIAS_TYPES = {"HAS_ALIAS", "HAS_PRODUCT", "HAS_SUBSIDIARY", "HAS_AFFILIATE", "HAS_OFFICIAL_NAME",
               "MONITORS_SCOPE_ENTITY", "OWNED_OR_OPERATED_BY"}
OWN_NAME_TYPES = {"group_name", "HAS_ALIAS", "HAS_OFFICIAL_NAME", "MONITORS_SCOPE_ENTITY", "search_keyword"}
ROLLUP_TYPES = {"HAS_PRODUCT", "HAS_SUBSIDIARY", "HAS_ALIAS"}  # T-004
WEAK_TYPES = {"HAS_AFFILIATE", "OWNED_OR_OPERATED_BY"}  # tagged but always reviewed (not in T-004)


@dataclass(frozen=True)
class Alias:
    """One matchable name for a monitoring group."""
    company_id: str
    text: str
    norm: str
    rel_type: str            # group_name | search_keyword | LOCAL_NAME | relationship type
    entity_type: str
    guarded: bool            # needs context (T-003)
    source_review: bool      # workbook Manual Review? = Yes
    local_name_id: str | None = None
    language: str | None = None
    shared_with: frozenset[str] = frozenset()


@dataclass
class TagMatch:
    """A company attribution for one article."""
    company_id: str
    matched_alias: str
    entity_type: str
    relationship_type: str
    matched_in: str                    # title | snippet
    confidence: float
    review_flag: bool
    status: str                        # accepted | needs_review
    reasons: list[str] = field(default_factory=list)
    local_name_id: str | None = None
    also_matched: list[str] = field(default_factory=list)


@dataclass
class Rejection:
    """Suppressed match with reason code (T-005)."""
    company_id: str
    alias: str
    reason: str


@dataclass
class TagOutcome:
    matches: list[TagMatch] = field(default_factory=list)
    rejected: list[Rejection] = field(default_factory=list)


def _split(v: object) -> list[str]:
    return [] if v is None or pd.isna(v) else [p.strip() for p in str(v).split(";") if p.strip()]


def _domain(url: str) -> str | None:
    host = (urlsplit(url).hostname or "").lower()
    return (host[4:] if host.startswith("www.") else host) or None


def load_context_terms(path: str | Path = "config/context_terms.txt") -> set[str]:
    """Generic education context terms (normalised)."""
    p = Path(path)
    if not p.exists():
        log.warning("Context terms file %s not found; ambiguous aliases will always need review", p)
        return set()
    return {normalise(line) for line in p.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")} - {""}


class EntityTagger:
    """Build once from the workbook, then call ``tag`` per article."""

    def __init__(self, wb: Workbook, context_terms: set[str] | None = None) -> None:
        cm, er, ln = wb["Company Master"], wb["Entity Relationships"], wb["Local Names"]
        active = set(cm.loc[cm["Active?"] == "Yes", "Company ID"])
        self.names = dict(zip(cm["Company ID"], cm["Company / Organization"]))
        self.context_terms = load_context_terms() if context_terms is None else context_terms
        self.ambiguous = set(cm.loc[cm["Ambiguous / Short Name?"] == "Yes", "Company ID"])
        self.company_context: dict[str, set[str]] = {}
        self.company_exclusions: dict[str, set[str]] = {}
        self.official_domains: dict[str, set[str]] = {}
        for _, r in cm.iterrows():
            cid = r["Company ID"]
            self.company_context[cid] = {normalise(t) for t in _split(r.get("Context Terms"))}
            self.company_exclusions[cid] = {normalise(t) for t in _split(r.get("Exclusion Terms"))}
            self.official_domains[cid] = {d for u in _split(r.get("Listed Websites"))
                                          if (d := _domain(u))}
        raw: list[Alias] = []
        for _, r in cm[cm["Company ID"].isin(active)].iterrows():
            cid = r["Company ID"]
            man = r.get("Manual Review?") == "Yes"
            raw.append(self._mk(cid, r["Company / Organization"], "group_name",
                                "Monitoring group", man))
            for kw in _split(r.get("Search Keywords")):
                raw.append(self._mk(cid, kw, "search_keyword", "Search keyword", man))
        for _, r in er[(er["Active?"] == "Yes") & er["Relationship Type"].isin(ALIAS_TYPES)
                       & er["Company ID"].isin(active)].iterrows():
            raw.append(self._mk(r["Company ID"], r["Object Entity"], r["Relationship Type"],
                                str(r["Object Entity Type"]), r["Manual Review?"] == "Yes"))
        for _, r in ln[ln["Company ID"].isin(active)].iterrows():
            raw.append(Alias(r["Company ID"], r["Local-Language / Native-Script Name"],
                             normalise(r["Local-Language / Native-Script Name"]), "LOCAL_NAME",
                             "Local-language / native-script name", False, False,
                             r["Local Name ID"], r["BCP-47 Language Tag"]))
        self.aliases = self._finalise(raw)
        self._compile()

    # ---- construction helpers -------------------------------------------------
    def _mk(self, cid: str, text: str, rel: str, etype: str, review: bool) -> Alias:
        norm = normalise(text)
        short = len(norm.replace(" ", "")) <= 3 and is_latin_only(norm)
        single = " " not in norm or len(norm) <= 4
        own = rel in OWN_NAME_TYPES
        guarded = short or (cid in self.ambiguous and own and single) or \
                  (cid in self.ambiguous and rel == "group_name")
        if rel == "HAS_PRODUCT" and not short:
            guarded = False
        return Alias(cid, text, norm, rel, etype, bool(guarded and norm), review)

    def _finalise(self, raw: list[Alias]) -> list[Alias]:
        """De-duplicate per (company, norm), preferring relationship rows; record sharing."""
        best: dict[tuple[str, str], Alias] = {}
        rank = {"LOCAL_NAME": 0, "group_name": 1}
        for a in raw:
            if not a.norm:
                continue
            key = (a.company_id, a.norm)
            cur = best.get(key)
            if cur is None or (cur.rel_type == "search_keyword" and a.rel_type != "search_keyword"):
                best[key] = a
            elif a.rel_type == "group_name" and cur.rel_type != "LOCAL_NAME":
                best[key] = a
        owners: dict[str, set[str]] = {}
        for (cid, norm) in best:
            owners.setdefault(norm, set()).add(cid)
        out = []
        for (cid, norm), a in best.items():
            sharing = frozenset(owners[norm] - {cid})
            out.append(Alias(**{**a.__dict__, "shared_with": sharing}))
        return out

    def _compile(self) -> None:
        """Index aliases: spaced scripts by token n-gram, unspaced scripts (CJK/Hangul) by substring."""
        self._by_norm: dict[str, list[Alias]] = {}
        for a in self.aliases:
            self._by_norm.setdefault(a.norm, []).append(a)
        self._spaced = {n for n in self._by_norm if not is_unspaced_script(n)}
        self._unspaced = sorted(n for n in self._by_norm if is_unspaced_script(n))
        self._max_tokens = max((len(n.split()) for n in self._spaced), default=1)
        log.info("Entity tagger: %d aliases (%d unique phrases)", len(self.aliases), len(self._by_norm))

    # ---- matching ---------------------------------------------------------------
    def _find(self, text: str) -> set[str]:
        """Every normalised alias phrase present in ``text``, including overlapping ones."""
        norm = normalise(text)
        tokens = norm.split()
        found: set[str] = set()
        for i in range(len(tokens)):
            for j in range(i + 1, min(len(tokens), i + self._max_tokens) + 1):
                phrase = " ".join(tokens[i:j])
                if phrase in self._spaced:
                    found.add(phrase)
        found.update(n for n in self._unspaced if n in norm)
        return found

    def _guard_ok_case(self, alias: Alias, original: str) -> bool:
        """Guarded Latin aliases must match with original casing (so verb 'act' != 'ACT'),
        unless the whole text is upper-case (headline style)."""
        if is_unspaced_script(alias.norm) or not is_latin_only(alias.text):
            return True
        if original.isupper():
            return True
        pattern = r"(?<![A-Za-z0-9])" + re.escape(alias.text) + r"(?![A-Za-z0-9])"
        return re.search(pattern, original) is not None

    def _has_context(self, cid: str, text_norm: str, found: set[str], domain: str | None,
                     own_norm: str) -> list[str]:
        """Approved context signals for company ``cid`` (T-003)."""
        signals: list[str] = []
        others = [a for a in self.aliases if a.company_id == cid and a.norm in found
                  and a.norm != own_norm and not a.guarded]
        if others:
            signals.append(f"co_occurs:{others[0].text}")
        if domain and any(domain == d or domain.endswith("." + d) for d in self.official_domains[cid]):
            signals.append(f"official_domain:{domain}")
        padded = f" {text_norm} "
        for t in self.company_context[cid] | self.context_terms:
            if t and (t in text_norm if is_unspaced_script(t) else f" {t} " in padded):
                signals.append(f"context_term:{t}")
                break
        return signals

    def tag(self, title: str, snippet: str | None = None, publisher_domain: str | None = None) -> TagOutcome:
        """Attribute an article to monitoring groups using title (preferred) and snippet."""
        out = TagOutcome()
        fields = {"title": title or "", "snippet": snippet or ""}
        both_norm = normalise(f"{fields['title']} {fields['snippet']}")
        hits: dict[str, dict[str, set[str]]] = {f: {} for f in fields}
        found_all: set[str] = set()
        for f, txt in fields.items():
            for n in self._find(txt):
                hits[f][n] = {n}
                found_all.add(n)
        per_company: dict[str, list[tuple[Alias, str]]] = {}
        for f in ("title", "snippet"):
            for n in hits[f]:
                for a in self._by_norm[n]:
                    if a.guarded and not self._guard_ok_case(a, fields[f]):
                        continue
                    if any(a is x for x, _ in per_company.get(a.company_id, [])):
                        continue
                    per_company.setdefault(a.company_id, []).append((a, f))
        for cid, items in per_company.items():
            # choose primary: title first, longest phrase, non-guarded first
            items.sort(key=lambda t: (t[1] != "title", t[0].guarded, -len(t[0].norm), t[0].text))
            alias, where = items[0]
            reasons: list[str] = []
            conf = 1.0 if where == "title" else 0.8
            review = alias.source_review
            status = "accepted"
            if alias.source_review:
                reasons.append("source_manual_review")
            # T-005 negative evidence
            excl = [t for t in self.company_exclusions[cid]
                    if t and (f" {t} " in f" {both_norm} " or (is_unspaced_script(t) and t in both_norm))]
            ctx = self._has_context(cid, both_norm, found_all, publisher_domain, alias.norm)
            strong_ctx = [s for s in ctx if not s.startswith("context_term:")]
            if excl and not strong_ctx:
                out.rejected.append(Rejection(cid, alias.text, f"exclusion_term:{excl[0]}"))
                continue
            if alias.guarded:
                if ctx:
                    conf = min(conf, 0.85 if where == "title" else 0.7)
                    reasons.append("ambiguous_alias_with_context:" + ctx[0])
                else:
                    conf, status, review = 0.4, "needs_review", True
                    reasons.append("ambiguous_alias_no_context")
            if alias.rel_type in WEAK_TYPES:
                conf = min(conf, 0.7)
                review = True
                reasons.append("parent_or_affiliate_mention")
            if alias.shared_with:
                own_name = self.names[cid].casefold() == alias.text.casefold()
                if not own_name:
                    conf, status, review = min(conf, 0.5), "needs_review", True
                    reasons.append("alias_shared_with:" + ",".join(sorted(alias.shared_with)))
            if conf < REVIEW_THRESHOLD:
                review = True
            out.matches.append(TagMatch(
                company_id=cid, matched_alias=alias.text, entity_type=alias.entity_type,
                relationship_type=alias.rel_type, matched_in=where, confidence=round(conf, 2),
                review_flag=review, status=status, reasons=reasons, local_name_id=alias.local_name_id,
                also_matched=sorted({a.text for a, _ in items[1:]} - {alias.text}),
            ))
        out.matches.sort(key=lambda m: (-m.confidence, m.company_id))
        return out
