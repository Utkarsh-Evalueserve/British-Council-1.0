# Ed-Tech Global News Monitoring Tool

Low-cost, multilingual news monitoring driven entirely by the Excel workbook in `config/`.
**Status: Phase 5 (Parallel.ai paid fallback with cap, log and kill switch) on top of Phases 1-4.**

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

## Phase 3: tag, geo-tag, deduplicate
```bash
python main.py --samples      # run samples/sample_articles.csv through the real rules and print results
python main.py --process      # process articles already collected in the database
```
- **Tagging** uses only workbook data (names, products, subsidiaries, local names). Ambiguous names (ETS, ACT...)
  need a context signal (`config/context_terms.txt`, a product/parent of the same group, or the official domain);
  otherwise they are stored as `needs_review`, never forced. Optional Company Master columns
  `Context Terms` and `Exclusion Terms` (semicolon lists) are used if you add them.
- **Geo-tagging** uses the Country-Language Master plus `config/geo_aliases.csv` (UK, USA...).
- **Dedup** runs D-001..D-004 and D-006. D-005 (needs article body text) and D-007 (needs machine translation)
  are intentionally not active.
- Add your own sample rows to the CSV (with the expected result) and re-run `python -m pytest`.

## Before a live run (checklist)
1. Runtime Config tab -> `USER_AGENT`: replace `contact-email` with a real address. Save and close Excel.
2. `python main.py --check-feeds` and read the verdict per feed (OK / FAIL / BLOCKED / EMPTY / STALE).
3. Publisher Feeds tab: set `Enabled by Default?` to Yes for OK feeds only; fix or delete URLs that FAIL; never enable BLOCKED feeds.
4. `python main.py --poc --collect`, then `python main.py --process`.

## Where the output is
- Raw database: `data/news_monitor.sqlite` (open with the VS Code "SQLite Viewer" extension).
- Excel/CSV for reading: `python main.py --export` writes `output/news_<date>.xlsx` and `.csv`
  (one row per unique article x company; duplicates merged; `Review Flag` marks uncertain matches).
  Run `--process` first so articles are tagged.

## Phase 4: official company sites
```bash
python main.py --poc --check-sites                 # discover how to follow each site (RSS / sitemap / page links)
python main.py --poc --collect --source official_site
python main.py --poc --collect --source all        # publisher feeds + official sites
```
Discovery order: advertised RSS/Atom -> common feed paths -> sitemap -> newsroom page links. The result is
cached in the database (re-checked every 7-30 days). Sites that block robots.txt, or answer 401/403/CAPTCHA, are
logged and skipped, never bypassed. Only title, URL, date and a short description are stored. Items already
stored are not re-added, and a site is skipped if fetched successfully within its cadence (`--force` overrides).

## You choose the dates (nothing runs on its own)
`--collect` and `--export` always need the publication date(s) you want (UTC). Pass them, or leave `--date` out
and the tool asks you:
```bash
python main.py --poc --collect --source all --date 2026-12-05
python main.py --poc --collect --source all --date 2026-12-03,2026-12-05
python main.py --poc --collect --source all --date 2026-12-01..2026-12-05
python main.py --process
python main.py --export --date 2026-12-05     # output/news_2026-12-05.xlsx
```
Only articles *published on those exact dates* are kept (undated items cannot be confirmed, so they are excluded).
Feeds and newsroom pages only expose recent items, so dates older than a few weeks may return little; the export
lists rows per date so empty days are visible. Exact-date runs ignore the cadence check. Future dates are refused.
The tool has no built-in schedule: when scheduling is added (Phase 6) you will still pass the dates explicitly.

## Parallel.ai key (used from Phase 5)
Copy `.env.example` to `.env` and put `PARALLEL_API_KEY=...` in it. Parallel.ai stays off unless
`PARALLEL_AI_ENABLED` = true in Runtime Config and the specific `parallel_ai_fallback` rows you want are set to Yes.

## Phase 5: Parallel.ai fallback (paid, off by default)
A paid call happens only when ALL of these are true:
1. `PARALLEL_AI_ENABLED` = true (Runtime Config) **and** the company's `parallel_ai_fallback` row is set to Yes
   (Search Configuration), **and** `PARALLEL_API_KEY` is in `.env`.
2. A trigger fired for that company. Defaults: `failed` (its official site failed / was blocked / had nothing usable),
   `ambiguous` (a needs_review match on your dates), `metadata_gap` (a tagged article with no date).
   Opt-in: `--triggers failed,ambiguous,metadata_gap,zero` (`zero` = no tagged article on your dates).
3. Today's call count (UTC, saved in the database, failures included) is below `MAX_PARALLEL_REQUESTS_PER_DAY`.

```bash
python main.py --poc --fallback --date 2026-12-05      # after --collect and --process for that date
python main.py --poc --run-all --date 2026-12-05       # collect -> process -> fallback -> process -> export
```
- Mode comes from `PARALLEL_CREDIT_MODE` (turbo | fast | basic | advanced). One call per company per market.
- **Kill switches** (any one blocks all paid calls, checked before every call): `--no-paid`; environment variable
  `PARALLEL_KILL_SWITCH=true`; or an empty file named `config/PARALLEL_DISABLED`. The run also stops itself on a
  rejected key (401/403), rate limiting (429) or 3 errors in a row.
- **Log:** every call is written to the database (`paid_calls`) and `logs/paid_calls.csv`: time, query, reason, group,
  mode, result count. The key is never logged.
- Results are stored as `collection_method = paid`, exact-date filtered, and tagged by the normal tagger
  (the search is not trusted to name the right company). Only a 300-character excerpt is kept.
