from pathlib import Path

import pytest

from src.loader import load_workbook

WORKBOOK = Path(__file__).resolve().parent.parent / "config" / "news_monitoring_master.xlsx"


@pytest.fixture(scope="session")
def wb():
    return load_workbook(WORKBOOK)


@pytest.fixture(scope="session")
def workbook_path():
    return WORKBOOK
