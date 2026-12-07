"""Read the master workbook, validate keys/FKs/QA counts, fail fast on errors.

Column names are used exactly as in the workbook. The Schema tab lists only a
subset of each sheet's columns, so required columns here = Schema fields plus
the extra columns the pipeline relies on (documented in REQUIRED_COLUMNS).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from .errors import WorkbookValidationError
from .runtime_config import RuntimeConfig, parse_runtime_config

log = logging.getLogger(__name__)

SHEETS = [
    "Code-Ready Master", "Schema", "Company Master", "Entity Relationships",
    "Local Names", "Country-Language Master", "Company-Country Matrix",
    "Search Configuration", "Dedup-Tag Rules", "Runtime Config",
]

# (sheet, primary key, required columns)
REQUIRED_COLUMNS: dict[str, list[str]] = {
    "Company Master": [
        "Company ID", "Company / Organization", "AKA / Brand Names",
        "Products / Services / Tests", "Official / Normalized Names",
        "Subsidiaries / Controlled Businesses", "Affiliates / Branches / Partnerships",
        "Parent / Owner / Operator", "Scope Entry Count", "Manual Review?",
        "Recommended Boolean Search Query", "Ambiguous / Short Name?",
        "Inferred Target Geography IDs", "Default Search Priority", "Active?",
    ],
    "Entity Relationships": [
        "Relationship ID", "Company ID", "Relationship Type", "Object Entity",
        "Evidence Source", "Active?", "Object Entity Type", "Confidence", "Manual Review?",
    ],
    "Local Names": [
        "Local Name ID", "Company ID", "Local-Language / Native-Script Name",
        "BCP-47 Language Tag", "Target Geography IDs", "Unicode Normalization",
        "Search Match Rule",
    ],
    "Country-Language Master": [
        "Geography ID", "Scope Geography", "Normalized Geography", "ISO / Market Code",
        "Primary Search Language", "Primary BCP-47", "Google News GL",
        "Google News HL", "Google News CEID",
    ],
    "Company-Country Matrix": [
        "Matrix ID", "Company ID", "Geography ID", "Market Relationship",
        "Enabled by Default?", "Search Priority",
    ],
    "Search Configuration": [
        "Config ID", "Company ID", "Geography ID", "Source Type", "Enabled by Default?",
        "Search Query", "Source URL / Endpoint", "Parallel Credit Policy", "Priority",
        "Cadence Hours", "Lookback Days", "Max Results", "Timeout Seconds",
        "Fallback Trigger", "Query Language Code",
    ],
    "Code-Ready Master": [
        "Config ID", "Company ID", "Geography ID", "Source Type", "Search Query",
        "Source URL / Endpoint",
    ],
    "Dedup-Tag Rules": ["Rule ID", "Stage", "Algorithm / Logic", "Threshold"],
    "Runtime Config": ["Config Key", "Default Value", "Type", "Allowed / Range", "Description"],
}

PRIMARY_KEYS = {
    "Company Master": "Company ID", "Entity Relationships": "Relationship ID",
    "Local Names": "Local Name ID", "Country-Language Master": "Geography ID",
    "Company-Country Matrix": "Matrix ID", "Search Configuration": "Config ID",
    "Code-Ready Master": "Config ID", "Dedup-Tag Rules": "Rule ID",
    "Runtime Config": "Config Key",
}

# Schema enums; HAS_OFFICIAL_NAME is present in the data but missing from the
# Schema tab -> accepted by agreement (treated as an alias type).
REL_TYPES = {
    "HAS_ALIAS", "HAS_PRODUCT", "HAS_SUBSIDIARY", "HAS_AFFILIATE", "HAS_LOCAL_NAME",
    "OWNED_OR_OPERATED_BY", "MONITORS_SCOPE_ENTITY", "HAS_OFFICIAL_NAME",
}
SOURCE_TYPES = {"google_news_rss", "official_site", "parallel_ai_fallback"}
FEED_SHEET = "Publisher Feeds"  # added in Phase 2 (not in the original Schema tab)
FEED_COLUMNS = [
    "Feed ID", "Publisher", "Feed URL", "Language BCP-47", "Geography ID", "Enabled by Default?",
    "Priority", "Cadence Hours", "Lookback Days", "Max Results", "Verification Status", "Notes",
]
PRIORITIES = {"High", "Medium", "Low"}
MARKET_REL = {
    "Global baseline", "Home / primary market", "Named operating market",
    "Language-relevant market", "Candidate market",
}
YESNO = {"Yes", "No"}


@dataclass
class Workbook:
    """All validated sheets plus typed runtime config."""

    path: Path
    sheets: dict[str, pd.DataFrame]
    runtime: RuntimeConfig
    warnings: list[str]
    qa_counts: dict[str, tuple[int, int | None]]  # metric -> (actual, expected)

    def __getitem__(self, name: str) -> pd.DataFrame:
        return self.sheets[name]


def _split(val: object) -> list[str]:
    if val is None or (isinstance(val, float) and pd.isna(val)) or pd.isna(val):
        return []
    return [p.strip() for p in str(val).split(";") if p.strip()]


def _read(path: Path) -> dict[str, pd.DataFrame]:
    try:
        raw = pd.read_excel(path, sheet_name=None, dtype=str, engine="openpyxl")
    except FileNotFoundError:
        raise WorkbookValidationError([f"Workbook not found: {path}"]) from None
    out: dict[str, pd.DataFrame] = {}
    missing = [s for s in SHEETS if s not in raw]
    if missing:
        raise WorkbookValidationError([f"Missing sheet(s): {', '.join(missing)}"])
    for name in SHEETS:
        df = raw[name].copy()
        df.columns = [str(c).strip() for c in df.columns]
        out[name] = df.dropna(how="all").reset_index(drop=True)
    try:
        feeds = pd.read_excel(path, sheet_name=FEED_SHEET, dtype=str, engine="openpyxl")
        feeds.columns = [str(c).strip() for c in feeds.columns]
        out[FEED_SHEET] = feeds.dropna(how="all").reset_index(drop=True)
    except ValueError:
        log.warning("No '%s' sheet in workbook; publisher RSS collection has no feeds", FEED_SHEET)
    # QA sheet has a title row and a header row, so read it headerless
    out["QA & Assumptions"] = pd.read_excel(
        path, sheet_name="QA & Assumptions", header=None, dtype=str, engine="openpyxl")
    return out


def _check_structure(sheets: dict[str, pd.DataFrame], errors: list[str]) -> None:
    for name, cols in REQUIRED_COLUMNS.items():
        df = sheets[name]
        absent = [c for c in cols if c not in df.columns]
        if absent:
            errors.append(f"{name}: missing column(s) {absent}")
            continue
        pk = PRIMARY_KEYS[name]
        blanks = df[pk].isna().sum()
        if blanks:
            errors.append(f"{name}: {blanks} blank {pk}")
        dups = df[pk][df[pk].duplicated()].unique().tolist()
        if dups:
            errors.append(f"{name}: duplicate {pk}: {dups[:5]}")


def _check_fk(df: pd.DataFrame, sheet: str, col: str, valid: set[str],
              target: str, errors: list[str], listed: bool = False) -> None:
    if col not in df.columns:
        return
    bad: set[str] = set()
    for v in df[col]:
        for item in (_split(v) if listed else ([] if pd.isna(v) else [str(v).strip()])):
            if item not in valid:
                bad.add(item)
    if bad:
        errors.append(f"{sheet}.{col}: {len(bad)} value(s) not in {target}: {sorted(bad)[:5]}")


def _check_enum(df: pd.DataFrame, sheet: str, col: str, allowed: set[str],
                errors: list[str]) -> None:
    bad = set(df[col].dropna().unique()) - allowed
    if bad or df[col].isna().any():
        errors.append(f"{sheet}.{col}: invalid/blank values {sorted(bad)[:5]} (allowed {sorted(allowed)})")


def _parse_expected(qa: pd.DataFrame) -> dict[str, int]:
    """Read 'Expected' numbers from the QA & Assumptions tab (column C)."""
    out: dict[str, int] = {}
    for _, row in qa.iterrows():
        metric, expected = row.iloc[0], row.iloc[2]
        if pd.isna(metric) or pd.isna(expected):
            continue
        m = re.match(r"^\s*(\d[\d,]*)", str(expected))
        if m and str(metric) in {
            "Monitoring groups", "Original scope mappings", "Verified local-name records",
            "Geographies", "Parallel.ai enabled rows",
        }:
            out[str(metric)] = int(m.group(1).replace(",", ""))
    return out


def load_workbook(path: str | Path) -> Workbook:
    """Load and validate the workbook; raise WorkbookValidationError listing all problems."""
    path = Path(path)
    log.info("Loading workbook %s", path)
    sheets = _read(path)
    errors: list[str] = []
    warnings: list[str] = []

    _check_structure(sheets, errors)
    if errors:  # structural problems make later checks meaningless
        raise WorkbookValidationError(errors)

    cm, er, ln = sheets["Company Master"], sheets["Entity Relationships"], sheets["Local Names"]
    cl, mx, sc = (sheets["Country-Language Master"], sheets["Company-Country Matrix"],
                  sheets["Search Configuration"])
    cr = sheets["Code-Ready Master"]
    companies, geos = set(cm["Company ID"]), set(cl["Geography ID"])

    # Foreign keys
    for sheet, df in [("Entity Relationships", er), ("Local Names", ln),
                      ("Company-Country Matrix", mx), ("Search Configuration", sc),
                      ("Code-Ready Master", cr)]:
        _check_fk(df, sheet, "Company ID", companies, "Company Master.Company ID", errors)
    for sheet, df in [("Company-Country Matrix", mx), ("Search Configuration", sc),
                      ("Code-Ready Master", cr)]:
        _check_fk(df, sheet, "Geography ID", geos, "Country-Language Master.Geography ID", errors)
    _check_fk(cm, "Company Master", "Inferred Target Geography IDs", geos,
              "Country-Language Master.Geography ID", errors, listed=True)
    _check_fk(ln, "Local Names", "Target Geography IDs", geos,
              "Country-Language Master.Geography ID", errors, listed=True)
    _check_fk(cr, "Code-Ready Master", "Config ID", set(sc["Config ID"]),
              "Search Configuration.Config ID", errors)

    # Enums
    _check_enum(er, "Entity Relationships", "Relationship Type", REL_TYPES, errors)
    _check_enum(sc, "Search Configuration", "Source Type", SOURCE_TYPES, errors)
    _check_enum(sc, "Search Configuration", "Enabled by Default?", YESNO, errors)
    _check_enum(sc, "Search Configuration", "Priority", PRIORITIES, errors)
    _check_enum(mx, "Company-Country Matrix", "Enabled by Default?", YESNO, errors)
    _check_enum(mx, "Company-Country Matrix", "Search Priority", PRIORITIES, errors)
    _check_enum(mx, "Company-Country Matrix", "Market Relationship", MARKET_REL, errors)
    _check_enum(cm, "Company Master", "Default Search Priority", PRIORITIES, errors)
    _check_enum(cm, "Company Master", "Active?", YESNO, errors)
    _check_enum(cm, "Company Master", "Ambiguous / Short Name?", YESNO, errors)
    _check_enum(er, "Entity Relationships", "Active?", YESNO, errors)

    # Conditional requirements
    need_q = sc[sc["Source Type"].isin(["google_news_rss", "parallel_ai_fallback"])]
    if need_q["Search Query"].isna().any():
        errors.append("Search Configuration: search/fallback rows with blank Search Query")
    need_u = sc[sc["Source Type"].isin(["google_news_rss", "official_site"])]
    if need_u["Source URL / Endpoint"].isna().any():
        errors.append("Search Configuration: google_news_rss/official_site rows with blank Source URL")
    if cr["Source URL / Endpoint"].isna().any():
        errors.append("Code-Ready Master: blank Source URL / Endpoint")
    for col in ("Cadence Hours", "Lookback Days", "Max Results", "Timeout Seconds"):
        if pd.to_numeric(sc[col], errors="coerce").isna().any():
            errors.append(f"Search Configuration.{col}: non-numeric or blank values")

    if FEED_SHEET in sheets:
        pf = sheets[FEED_SHEET]
        absent = [c for c in FEED_COLUMNS if c not in pf.columns]
        if absent:
            errors.append(f"{FEED_SHEET}: missing column(s) {absent}")
        else:
            if pf["Feed ID"].isna().any() or pf["Feed ID"].duplicated().any():
                errors.append(f"{FEED_SHEET}: blank or duplicate Feed ID")
            _check_fk(pf, FEED_SHEET, "Geography ID", geos,
                      "Country-Language Master.Geography ID", errors)
            _check_enum(pf, FEED_SHEET, "Enabled by Default?", YESNO, errors)
            _check_enum(pf, FEED_SHEET, "Priority", PRIORITIES, errors)
            if (~pf["Feed URL"].fillna("").str.startswith("https://")).any():
                errors.append(f"{FEED_SHEET}: every Feed URL must start with https://")
            for col in ("Cadence Hours", "Lookback Days", "Max Results"):
                if pd.to_numeric(pf[col], errors="coerce").isna().any():
                    errors.append(f"{FEED_SHEET}.{col}: non-numeric or blank values")

    # Matrix pair uniqueness
    if mx.duplicated(["Company ID", "Geography ID"]).any():
        errors.append("Company-Country Matrix: duplicate (Company ID, Geography ID) pairs")

    # QA counts (recomputed; workbook formulas are not trusted)
    expected = _parse_expected(sheets["QA & Assumptions"])
    n_groups, n_geos = len(cm), len(cl)
    par_on = int(((sc["Source Type"] == "parallel_ai_fallback")
                  & (sc["Enabled by Default?"] == "Yes")).sum())
    scope_total = int(pd.to_numeric(cm["Scope Entry Count"], errors="coerce").fillna(0).sum())
    qa = {
        "Monitoring groups": (n_groups, expected.get("Monitoring groups")),
        "Original scope mappings": (scope_total, expected.get("Original scope mappings")),
        "Verified local-name records": (len(ln), expected.get("Verified local-name records")),
        "Geographies": (n_geos, expected.get("Geographies")),
        "Company-country matrix rows": (len(mx), n_groups * n_geos),
        "Parallel.ai enabled rows": (par_on, expected.get("Parallel.ai enabled rows", 0)),
    }
    for metric, (actual, exp) in qa.items():
        if exp is None:
            warnings.append(f"QA: no expected value found for '{metric}' (actual {actual})")
        elif metric == "Parallel.ai enabled rows":
            # The shipped workbook has 0, but enabling fallback rows is a deliberate user choice (Phase 5).
            # Paid calls still need PARALLEL_AI_ENABLED, a fired trigger and the daily cap.
            if actual != exp:
                warnings.append(f"{actual} Parallel.ai fallback rows are enabled (workbook default is {exp}). "
                                "Paid calls still need PARALLEL_AI_ENABLED=true, a fired trigger and the daily cap.")
        elif actual != exp:
            errors.append(f"QA check failed: {metric} = {actual}, expected {exp}")
    if len(mx) != 182 * 80 and "Monitoring groups" in expected:
        pass  # covered by matrix check above

    # Consistency warnings (not fatal)
    enabled_cr = set(sc.loc[(sc["Enabled by Default?"] == "Yes") & (sc["Source Type"] != "parallel_ai_fallback"),
                            "Config ID"])
    if set(cr["Config ID"]) != enabled_cr:
        warnings.append("Code-Ready Master Config IDs differ from enabled free-source Search Configuration rows")
    en_pairs = set(zip(mx.loc[mx["Enabled by Default?"] == "Yes", "Company ID"],
                       mx.loc[mx["Enabled by Default?"] == "Yes", "Geography ID"]))
    gn = sc[(sc["Source Type"] == "google_news_rss") & (sc["Enabled by Default?"] == "Yes")]
    if en_pairs != set(zip(gn["Company ID"], gn["Geography ID"])):
        warnings.append("Enabled matrix pairs differ from enabled google_news_rss search configs")
    no_geo = int(cm["Inferred Target Geography IDs"].isna().sum())
    if no_geo:
        warnings.append(f"{no_geo} companies have no inferred target geography (global-only)")
    manual = int((cm["Manual Review?"] == "Yes").sum())
    if manual:
        warnings.append(f"{manual} companies flagged Manual Review (will carry to review flag)")

    runtime = parse_runtime_config(sheets["Runtime Config"], errors)

    if errors:
        raise WorkbookValidationError(errors)
    for w in warnings:
        log.warning(w)
    return Workbook(path=path, sheets=sheets, runtime=runtime, warnings=warnings, qa_counts=qa)
