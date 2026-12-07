import pandas as pd
import pytest

from src.loader import WorkbookValidationError, load_workbook
from src.loader.runtime_config import parse_runtime_config


def test_real_workbook_counts(wb):
    assert wb.qa_counts["Monitoring groups"] == (182, 182)
    assert wb.qa_counts["Geographies"] == (80, 80)
    assert wb.qa_counts["Company-country matrix rows"] == (14560, 14560)
    assert wb.qa_counts["Verified local-name records"] == (44, 44)
    assert wb.qa_counts["Parallel.ai enabled rows"] == (0, 0)


def test_runtime_defaults_typed(wb):
    r = wb.runtime
    assert r["PARALLEL_AI_ENABLED"] is False
    assert r["MAX_PARALLEL_REQUESTS_PER_DAY"] == 100
    assert r["FUZZY_TITLE_THRESHOLD"] == 0.92
    assert r["RESPECT_ROBOTS_TXT"] is True
    assert r.user_agent_is_placeholder


def test_missing_file():
    with pytest.raises(WorkbookValidationError):
        load_workbook("nope.xlsx")


def _rewrite(src, dst, mutate):
    sheets = pd.read_excel(src, sheet_name=None, dtype=str, header=None)
    mutate(sheets)
    with pd.ExcelWriter(dst) as w:
        for name, df in sheets.items():
            df.to_excel(w, sheet_name=name, index=False, header=False)


def test_broken_foreign_key_fails_fast(workbook_path, tmp_path):
    out = tmp_path / "bad_fk.xlsx"

    def mutate(s):
        df = s["Search Configuration"]
        df.iloc[1, 1] = "CAP-999"  # first data row, Company ID

    _rewrite(workbook_path, out, mutate)
    with pytest.raises(WorkbookValidationError) as e:
        load_workbook(out)
    assert any("CAP-999" in m for m in e.value.errors)


def test_duplicate_primary_key_and_parallel_enabled(workbook_path, tmp_path):
    out = tmp_path / "bad_pk.xlsx"

    def mutate(s):
        cm = s["Company Master"]
        cm.iloc[2, 0] = cm.iloc[1, 0]  # duplicate Company ID
        sc = s["Search Configuration"]
        hdr = list(sc.iloc[0])
        row = sc.index[sc[hdr.index("Source Type")] == "parallel_ai_fallback"][0]
        sc.iloc[row, hdr.index("Enabled by Default?")] = "Yes"

    _rewrite(workbook_path, out, mutate)
    with pytest.raises(WorkbookValidationError) as e:
        load_workbook(out)
    text = str(e.value)
    assert "duplicate Company ID" in text


def test_runtime_range_violation():
    df = pd.DataFrame([{"Config Key": "LOOKBACK_DAYS", "Default Value": "99", "Type": "integer",
                        "Allowed / Range": "1-30", "Description": ""}])
    errs: list[str] = []
    parse_runtime_config(df, errs)
    assert errs and "LOOKBACK_DAYS" in errs[0]


def test_enabling_parallel_rows_is_allowed_with_a_note(workbook_path, tmp_path):
    """Regression: enabling fallback rows (a documented user action) must not fail validation."""
    import pandas as pd
    out = tmp_path / "par_on.xlsx"
    sheets = pd.read_excel(workbook_path, sheet_name=None, dtype=str, header=None)
    sc = sheets["Search Configuration"]
    hdr = list(sc.iloc[0])
    rows = sc.index[sc[hdr.index("Source Type")] == "parallel_ai_fallback"]
    sc.loc[rows, hdr.index("Enabled by Default?")] = "Yes"
    with pd.ExcelWriter(out) as w:
        for n, df in sheets.items():
            df.to_excel(w, sheet_name=n, index=False, header=False)
    wb2 = load_workbook(out)
    assert wb2.qa_counts["Parallel.ai enabled rows"] == (182, 0)
    assert any("182 Parallel.ai fallback rows are enabled" in w for w in wb2.warnings)
