# Ed-Tech Global News Monitoring Tool

A low-cost, multilingual news monitor for the British Council Ed-Tech scope (182 monitoring groups, 80 geographies).
It reads **free sources first** (publisher RSS feeds and company newsrooms), tags every article to the right
company, removes duplicates, tags countries, and writes a clean Excel file. **Parallel.ai** (paid) is an optional,
capped last resort. Everything it monitors comes from one Excel workbook, so you can change scope without code.

You choose the dates. **Nothing runs by itself.**

---------------------------------------------------------------------------------------------------

## QUICK START: one command for everything
```bash
python main.py --full --date 2026-12-07
```
For the date(s) you give (or the ones you type when asked), this searches **every company in the workbook** three ways:
1. **Web search** with Parallel.ai (one request per company; needs `PARALLEL_API_KEY` in `.env`),
2. the **company's own website** (RSS / sitemap / newsroom page), and
3. the **publisher feeds**,
then tags articles to companies, removes duplicates, tags countries and writes `output/news_<date>.xlsx`.
It first prints a plan (companies, sites, feeds, request count and limit) and asks `Start now? [y/N]`; add `--yes` to skip the question.
- Parallel.ai limit: the Runtime Config cap is 100 requests/day; for all 182 companies add `--max-paid 182`.
- `--no-paid` runs without web search. `--groups CAP-036,CAP-125` limits it to some companies.
- The workbook sheet **Articles** has matched companies; **Unmatched** lists articles on your dates that matched no company.

---------------------------------------------------------------------------------------------------

## 1. Set up (once)
1. Install **Python 3.11+** (python.org, tick "Add to PATH") and **VS Code** with the Python extension.
2. Get the project (`git clone ...`, or download the ZIP) and open the folder in VS Code.
3. In the VS Code terminal:
   ```bash
   py -3.11 -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```
   (If PowerShell blocks activation: `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.)
4. In `config/news_monitoring_master.xlsx` > **Runtime Config** > row `USER_AGENT`: replace `contact-email` with a
   real address, e.g. `OrgNewsMonitor/1.0 (+you@company.com)`. Live runs are refused until you do. Close Excel afterwards.
5. Check everything is wired: `python main.py --validate-only` (six `[PASS]` lines) and `python -m pytest`.

## 2. The workbook: what to edit
`config/news_monitoring_master.xlsx` is the single source of truth. Edit it, save, **close Excel**, re-run.

| Tab | What it controls | Typical edit |
|---|---|---|
| Company Master | Groups, aliases, products, ambiguity flag | Add aliases; optional columns `Context Terms`, `Exclusion Terms` (semicolon lists) to sharpen ambiguous names |
| Entity Relationships / Local Names | Product-parent roll-up, native-script names | Add products/subsidiaries/local names |
| Company-Country Matrix | Which company-market pairs are candidates | Set `Enabled by Default?` to Yes after validating a market |
| Search Configuration | Executable sources per company/market | Enable rows; Parallel.ai rows are `parallel_ai_fallback` |
| **Publisher Feeds** | News publisher RSS feeds | Test with `--check-feeds`, then set Yes for OK feeds |
| Runtime Config | Cap, lookback, timeouts, thresholds, `USER_AGENT`, `PARALLEL_AI_ENABLED` | See the cheat sheet in the tab |

Disabled rows stay disabled. Nothing is hard-coded: companies, aliases, countries, languages and queries all come from here.

## 3. Everyday use
Always tell it the **publication date(s)** (UTC): one date, a list, or a range.
```bash
python main.py --poc --run-all --date 2026-12-05             # whole sequence for one date
python main.py --poc --run-all --date 2026-12-01..2026-12-05
```
`--run-all` = collect free sources -> process (tag, geo-tag, de-duplicate) -> paid fallback (only if allowed)
-> process -> export + run report. If you leave out `--date`, the tool asks you. Drop `--poc` to use the full
workbook scope; `--poc` uses `config/poc_subset.json` (15 groups, 5 geographies). Add `--no-paid` to forbid Parallel.ai.

Step by step instead of `--run-all`:
```bash
python main.py --dry-run --poc --date 2026-12-05    # preview: planned queries, estimated paid calls, no network
python main.py --check-feeds                         # which publisher feeds work (OK / FAIL / BLOCKED / EMPTY / STALE)
python main.py --poc --check-sites                   # how each company site will be followed
python main.py --poc --collect --source all --date 2026-12-05
python main.py --process
python main.py --poc --fallback --date 2026-12-05    # optional, paid
python main.py --export --date 2026-12-05
python main.py --report --date 2026-12-05            # run report only
python main.py --samples                             # run the bundled test articles through the rules
```
Only articles **published on the dates you give** are kept (articles without a date cannot be confirmed and are
excluded). Feeds and newsroom pages show only recent items (days to weeks), so run it close to the date you want.

## 4. What you get (`output/`)
`news_<dates>.xlsx` and `news_<dates>.csv`, plus `run_report_<dates>.txt`. The workbook has:
- **Articles**: one row per unique article x company: title, URL, source, published date (UTC), language, monitoring
  group, matched alias, entity type, country, confidence, review flag/reason, collection method (free/paid), copies merged.
- **Review Queue**: only the rows a person should check (amber). **Run Report**: queries run, articles found,
  duplicates removed, review count, paid calls vs the cap, errors. **Problems**, **Paid Calls**, **Read Me**.

The raw database is `data/news_monitor.sqlite` (open with the VS Code *SQLite Viewer* extension). It upgrades itself
when the program is updated; no data is lost.

## 5. Cost and safety controls
- **Free first.** Parallel.ai is **off** (`PARALLEL_AI_ENABLED = false`). A paid call needs all three: enabled in
  Runtime Config *and* the company's fallback row set to Yes; a trigger fired (official site failed/blocked, an
  ambiguous match on your dates, an undated article; `zero` is opt-in); and today's calls below
  `MAX_PARALLEL_REQUESTS_PER_DAY`. The count is saved across restarts and failures count.
- **Kill switches:** `--no-paid`; environment variable `PARALLEL_KILL_SWITCH=true`; an empty file
  `config/PARALLEL_DISABLED`. The run also stops on a rejected key, rate limiting, or 3 errors in a row.
- Every paid call is logged (time, query, reason, group, results) in the database and `logs/paid_calls.csv`.
- **API key:** `copy .env.example .env`, then put `PARALLEL_API_KEY=...` in `.env`. It is git-ignored and never printed.
- **Polite and lawful:** robots.txt is checked on every request (including redirects); randomised delays, exponential
  backoff, a clear User-Agent. Logins, paywalls, 401/403 and CAPTCHAs are **never bypassed**. Only metadata is kept
  (title, URL, source, date, a snippet of at most 300 characters), never full article text.
- Google News RSS is off by default because its robots.txt disallows it. A feed appearing in the workbook is a discovery
  seed, not permission: check each publisher's terms (some, e.g. the BBC, restrict feeds to non-commercial use).
- Retention: `python main.py --purge-old` shows what is older than `DATA_RETENTION_DAYS`; add `--yes` to delete it.

## 6. Scheduling (optional)
See **docs/SCHEDULING.md** for Windows Task Scheduler. You create the task; the tool never schedules itself.

## 7. How matching works (and its limits)
- **Tagging:** names, products, subsidiaries and native-script local names from the workbook are matched in the title
  (preferred) and snippet, then rolled up to the monitoring group. Ambiguous names (ETS, ACT, 3-letter acronyms) need
  context (a product of the same group, an education term from `config/context_terms.txt`, or the official domain);
  otherwise they are flagged `needs_review`, never forced. Shared aliases are accepted for the group actually named
  that way and flagged for the other. Articles from a company's own site are attributed to it with full confidence.
- **Geography:** a country needs one strong signal (name in the title) or two medium ones (e.g. publisher country domain
  plus feed locale). UK/USA/UAE-style abbreviations live in `config/geo_aliases.csv`.
- **Duplicates:** exact URL, same publisher+title+day, near-identical titles (>= 0.92, titles under 35 characters never
  merged), syndicated copies linked (same lead, same company). Different companies are never merged.
- **Known limits:** content-fingerprint dedup (D-005) is off because we do not store article text; translation linking
  (D-007) is off because it needs machine translation. A generic education word list cannot tell "ACT government school
  funding" from the test provider: use `Context Terms` / `Exclusion Terms` for such cases. The Language column shows the
  feed's language, not a detected one. Japanese and Chinese local-language coverage depends on feeds you add.

## 8. Troubleshooting
| Symptom | Fix |
|---|---|
| `Refusing live run: USER_AGENT ... placeholder` | Put a real contact in Runtime Config > `USER_AGENT` |
| `Please give the date(s) ... --date` | Add `--date 2026-12-05` (or run in a terminal and answer the prompt) |
| `No module named ...` | The environment is not active: `.venv\Scripts\activate`, or use `.venv\Scripts\python.exe` |
| `Permission denied` on the workbook | Close it in Excel |
| A feed shows FAIL/BLOCKED | Fix the URL in **Publisher Feeds** or leave it disabled (BLOCKED = site says no) |
| Zero articles for a date | Feeds do not reach back that far; collect closer to the date, check the Problems sheet |
| `git pull` cannot reach github.com | VPN/proxy issue; reconnect, or download the ZIP |
| `Parallel.ai NOT used: ...` | The message names the reason (disabled, key missing, kill switch, cap) |

## 9. Project layout
```
main.py                 command line entry point
config/                 workbook, poc_subset.json, context_terms.txt, geo_aliases.csv
src/loader/             read + validate the workbook (fails fast on key errors)
src/planning/           what to run today (enabled rows, priority, cadence)
src/collectors/         publisher_rss, official_site, google_news_rss (off), parallel_fallback, http (polite fetcher)
src/processing/         normalise, entity_tagger, geo_tagger, dedup, dates, pipeline
src/storage/            SQLite via SQLAlchemy (portable to Postgres)
src/reporting/          export (Excel/CSV) and run report
scripts/, docs/         Windows scheduler helper and guide
samples/, tests/        sample articles with expected results; pytest suite
```
Built in six phases: setup/loader/dry-run, free collection, tagging/dedup/geo, official sites, Parallel.ai fallback,
export/report/scheduling. Run `python -m pytest` after any change (about 130 tests).
