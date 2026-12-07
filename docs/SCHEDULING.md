# Scheduling on Windows (optional)

**Nothing in this tool runs by itself.** It only runs when you type a command, or when *you* create a Windows
scheduled task as described here. Skip this page if you prefer to run it by hand with `--date`.

## What the scheduled task does
It runs `scripts\run_scheduled.bat`, which executes the whole sequence for the date you give it:
collect free sources -> process -> Parallel.ai fallback (only if you enabled it) -> process -> export.
Results: the Excel file in the `output` folder, and messages appended to `logs\scheduled_run.log`.

## Choose the date setting
| Argument | Meaning | Use for |
|---|---|---|
| `yesterday` | the previous calendar day, UTC | a daily task |
| `today` | the current UTC day (may be incomplete) | an end-of-day task |
| `2026-12-05` | one exact date | a one-off task |

Because feeds only show recent items, a **daily** task for `yesterday` is the reliable way to avoid gaps.
UTC days start at 00:00 UTC (05:30 in India, 08:00 in China, 09:00 in Japan, 00:00 in the UK in winter);
schedule the task after that so "yesterday" is complete.

## Set it up (about 5 minutes)
Before you start: the tool works when you run `python main.py --poc --run-all --date 2026-12-05` by hand,
the contact email is in the `USER_AGENT` row of Runtime Config, and your Excel file is **closed**.

1. Open **Task Scheduler** (Start menu) -> **Create Task...** (not "Basic Task").
2. **General:** Name `EdTechNewsMonitor`. Choose **Run only when user is logged on** (no password needed).
3. **Triggers -> New...:** Daily, at the time you want (for example 08:30), **Enabled**.
4. **Actions -> New...:** Action *Start a program*
   - **Program/script:** the full path to the batch file, e.g.
     `C:\Users\<you>\british-council-1.0\scripts\run_scheduled.bat`
   - **Add arguments:** `yesterday --poc --no-paid`   (remove `--no-paid` only when you want Parallel.ai to run)
   - **Start in:** `C:\Users\<you>\british-council-1.0`
5. **Conditions:** tick *Start only if the following network connection is available: Any connection*.
   Untick *Start the task only if the computer is on AC power* on a laptop if you want it to run on battery.
6. **Settings:** tick *Run task as soon as possible after a scheduled start is missed*.
7. OK. Right-click the task -> **Run** once to test, then read `logs\scheduled_run.log` and open the newest
   file in `output`.

The same thing from a terminal (adjust the path):
```bash
schtasks /Create /TN "EdTechNewsMonitor" /SC DAILY /ST 08:30 /TR "C:\Users\<you>\british-council-1.0\scripts\run_scheduled.bat yesterday --poc --no-paid"
```

## Safety while scheduled
- **Paid calls:** add `--no-paid` to the arguments and Parallel.ai is never called. Without it, paid calls
  still need: enabled in Runtime Config, the company row set to Yes, a fired trigger, and the daily cap.
  You can also stop paid calls instantly by creating an empty file `config\PARALLEL_DISABLED`.
- **Stop everything:** right-click the task -> **Disable**, or `schtasks /Delete /TN "EdTechNewsMonitor" /F`.
- The computer must be on, and the tool needs internet access. A missed run is retried after the PC wakes if you
  ticked step 6.
- Keep Excel closed while a run is due; Windows locks the workbook while it is open.
- The scheduled run uses your workbook as it is: disabled feeds, sites and markets stay disabled.

## Checking it worked
- `logs\scheduled_run.log`: last lines show `finished with exit code 0`.
- `output\news_<date>.xlsx`: open the **Run Report** and **Problems** sheets first.
- Exit code 3 usually means the contact email is still a placeholder; 2 means a date was missing or invalid.
