from src.processing.samples import run_samples
from src.reporting.export import COLUMNS, build_rows, export


def test_export_rows_merge_duplicates_and_flag_review(wb, tmp_path):
    store, ids, _ = run_samples(wb)
    df = build_rows(store, wb)
    assert list(df.columns) == COLUMNS
    duo = df[df["URL"].str.endswith("/d01")]
    assert len(duo) == 1 and duo.iloc[0]["Copies Merged"] == 3          # D01+D02+D03 stored once
    s14 = df[df["Article Title"].str.startswith("Pearson and ETS")]
    assert sorted(s14["Company ID"]) == ["CAP-041", "CAP-125"]          # two companies, one article
    ets = df[df["Article Title"].str.startswith("EU ETS")]
    assert ets.iloc[0]["Review Flag"] == "Yes"
    assert not df["Article Title"].str.startswith("Congress").any()      # untagged hidden by default
    csv_p, xlsx_p, n = export(store, wb, tmp_path)
    assert csv_p.exists() and xlsx_p.exists() and n == len(df)
