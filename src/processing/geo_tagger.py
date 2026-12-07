"""Geography tagging (G-001, G-002) from the Country-Language Master.

Origin (publisher/feed locale) is recorded separately from market relevance. A geography is
accepted when there is one high-confidence signal or at least two medium-confidence signals
and the combined score reaches the threshold (0.75).
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from src.loader.workbook import Workbook
from .text import is_unspaced_script, normalise

THRESHOLD = 0.75
HIGH_TITLE, MEDIUM_SNIPPET, MEDIUM_TLD, MEDIUM_FEED = 0.85, 0.6, 0.5, 0.5
HIGH_MIN, MEDIUM_MIN = 0.8, 0.5
_TLD_OVERRIDES = {"GB": "uk"}  # ccTLD differs from the ISO code


@dataclass
class GeoTag:
    geography_id: str
    confidence: float
    signals: list[str] = field(default_factory=list)


@dataclass
class GeoOutcome:
    tags: list[GeoTag] = field(default_factory=list)
    publisher_country: str | None = None   # G-001: article origin, not relevance
    below_threshold: list[GeoTag] = field(default_factory=list)


class GeoTagger:
    """Built from the workbook plus optional config/geo_aliases.csv."""

    def __init__(self, wb: Workbook, alias_path: str | Path = "config/geo_aliases.csv") -> None:
        cl = wb["Country-Language Master"]
        cl = cl[cl["Geography ID"] != "GEO-001"]
        self.names: dict[str, str] = {}
        self.tld: dict[str, str] = {}
        self._phrases: list[tuple[str, str, bool, str]] = []  # (norm|raw, geo, case_sensitive, label)
        for _, r in cl.iterrows():
            gid = r["Geography ID"]
            self.names[gid] = r["Normalized Geography"]
            iso = str(r["ISO / Market Code"])
            if re.fullmatch(r"[A-Z]{2}", iso):
                self.tld[_TLD_OVERRIDES.get(iso, iso.lower())] = gid
            labels = [r["Normalized Geography"]] + [
                p.strip() for p in str(r.get("Local Geography Name(s)", "")).split(";") if p.strip()]
            for lab in labels:
                n = normalise(lab)
                if n and n not in {"worldwide", "global"}:
                    self._phrases.append((n, gid, False, lab))
        p = Path(alias_path)
        if p.exists():
            with p.open(encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    cs = row["Case Sensitive?"].strip().lower() == "yes"
                    self._phrases.append((row["Alias"] if cs else normalise(row["Alias"]),
                                          row["Geography ID"], cs, row["Alias"]))

    def _mentions(self, text: str) -> dict[str, str]:
        found: dict[str, str] = {}
        norm = normalise(text)
        padded = f" {norm} "
        for phrase, gid, cs, label in self._phrases:
            if gid in found:
                continue
            if cs:
                if re.search(r"(?<![A-Za-z0-9])" + re.escape(phrase) + r"(?![A-Za-z0-9])", text):
                    found[gid] = label
            elif is_unspaced_script(phrase):
                if phrase in norm:
                    found[gid] = label
            elif f" {phrase} " in padded:
                found[gid] = label
        return found

    def tag(self, title: str, snippet: str | None = None, publisher_domain: str | None = None,
            feed_geography_id: str | None = None) -> GeoOutcome:
        signals: dict[str, list[tuple[str, float]]] = {}
        for gid, label in self._mentions(title or "").items():
            signals.setdefault(gid, []).append((f"title_mention:{label}", HIGH_TITLE))
        for gid, label in self._mentions(snippet or "").items():
            signals.setdefault(gid, []).append((f"snippet_mention:{label}", MEDIUM_SNIPPET))
        out = GeoOutcome()
        if publisher_domain:
            gid = self.tld.get(publisher_domain.rsplit(".", 1)[-1])
            if gid:
                out.publisher_country = gid
                signals.setdefault(gid, []).append((f"publisher_tld:.{publisher_domain.rsplit('.', 1)[-1]}", MEDIUM_TLD))
        if feed_geography_id and feed_geography_id in self.names:
            signals.setdefault(feed_geography_id, []).append(("feed_locale", MEDIUM_FEED))
        for gid, sigs in signals.items():
            miss = 1.0
            for _, c in sigs:
                miss *= 1 - c
            score = round(1 - miss, 2)
            tag = GeoTag(gid, score, [s for s, _ in sigs])
            high = any(c >= HIGH_MIN for _, c in sigs)
            mediums = sum(1 for _, c in sigs if MEDIUM_MIN <= c < HIGH_MIN)
            ok = (high or mediums >= 2) and score >= THRESHOLD
            (out.tags if ok else out.below_threshold).append(tag)
        out.tags.sort(key=lambda t: -t.confidence)
        return out
