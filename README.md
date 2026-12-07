# Ed-Tech Global News Monitoring Tool

Low-cost, multilingual news monitoring driven entirely by the Excel workbook in `config/`.
**Status: Phase 2 (free-source collection + SQLite storage, POC subset).**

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

## Phase 2: collect (POC)
```bash
python main.py --poc --dry-run          # see the planned POC queries
python main.py --poc --collect          # publisher RSS feeds -> data/news_monitor.sqlite
```
Publisher feeds are listed in the **Publisher Feeds** tab (added in Phase 2). All feeds ship disabled
and unverified: test each URL, then set `Enabled by Default?` to Yes. Google News RSS is not used by
default because its robots.txt disallows it (`--source google_news_rss` exists but will be blocked).
The POC subset lives in `config/poc_subset.json`. A live run is refused until the USER_AGENT contact is set,
and every fetch honours robots.txt. Each attempt (ok / blocked / error) is written to the `fetch_log` table.
