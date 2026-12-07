# Ed-Tech Global News Monitoring Tool

Low-cost, multilingual news monitoring driven entirely by the Excel workbook in `config/`.
**Status: Phase 1 (setup, workbook loader, validation, dry-run).** Collectors arrive in later phases.

## Setup
1. Install Python 3.11+.
2. `pip install -r requirements.txt`
3. Copy `.env.example` to `.env` (only needed once Parallel.ai is enabled). Never commit `.env`.

## Run
```bash
python main.py --validate-only
python main.py --dry-run
python main.py --dry-run --groups CAP-001,CAP-003 --countries GEO-001,CZ --show 0
python -m pytest
```
To change what runs, edit `config/news_monitoring_master.xlsx` (e.g. set a Search Configuration or
Company-Country Matrix row to Yes) and re-run. Nothing is hardcoded.

## Before any live run
Replace `contact-email` in the `USER_AGENT` row of the Runtime Config tab with a real contact.
