# Server Disk Capacity Monitor

CLI for daily server disk/inode snapshots (CSV) and JSON alert rules.

## Tests — review these before the implementation

Run the included suite:

    python -m unittest -v

`test_alerts.py` has 31 tests for parsing, thresholds, hysteresis, gaps, streaks/forecasts, duplicates, inode
state, sorting, CLI errors, and sample output.

## Run

Python 3.8 or newer; standard library only, nothing else to install.

    python alerts.py
    python alerts.py disk_usage.csv rules.json

Included CSV and JSON run as-is; replace their paths for your own data. Alerts print as
`date|rule_id|host|condition`; warnings/errors go to stderr. Exit codes: 0 success, 1 input error, 2 wrong
arguments. `python alerts.py` starts the interactive file-or-paste flow.

## Input format

The CSV must contain these columns (order can vary):

    date,host,used_gb,total_gb,inode_pct

Rules are a JSON array. Each rule also needs `id`, `host`, and `type`. Use the included `rules.json` as a
working example. Type-specific fields:

- `utilization_pct`: `threshold_pct`; optional `hysteresis_pct` (defaults to 0).
- `daily_growth_gb`: `min_delta_gb`, `streak_days`.
- `days_to_full`: `lookback_days`, `max_days_left`.
- `inode_divergence`: `min_gap_pct`.

## Decisions we made

These choices define how the monitor handles ambiguous or imperfect real-world data:

- **Missing dates:** We do not fill gaps. A missing calendar day breaks growth streaks and forecast history.
- **Forecast history:** We wait for `lookback_days + 1` consecutive dates before evaluating `days_to_full`.
- **Alert re-arming:** Rules start armed and fire on a false-to-true transition. Gaps or unknown values re-arm
  non-utilization rules. Utilization uses hysteresis, and its latch survives calendar gaps.
- **Inode divergence:** It may alert on the first qualifying day, including the first day after a gap.
- **Duplicate rows:** Identical parsed host/date rows collapse silently. Conflicting disk values discard that
  host/date with one warning. If only inode values conflict, we keep disk data and mark inode usage unknown.
- **Bad telemetry:** Dates must be strict `YYYY-MM-DD`. Blank hosts, missing/non-numeric/non-finite or negative
  `used_gb`, and missing/non-numeric/non-finite or non-positive `total_gb` cause the row to be skipped.
  Invalid/out-of-range inode usage is unknown, but disk data remains usable. We keep `used_gb > total_gb` with a warning.
- **CSV headers:** We match by header name, ignoring case and surrounding spaces; UTF-8 BOMs are accepted.
- **Bad rules:** We skip invalid rules with warnings; booleans and non-finite numbers are invalid. Missing
  `hysteresis_pct` defaults to 0. Distinct rules may share an ID and still run.
- **Growth:** A daily increase equal to `min_delta_gb` counts; an increase below it resets the streak. An alert
  fires once when the configured streak length is reached.
- **Resized disks:** We use each day's own `total_gb`; growth is measured from `used_gb`.
- **Empty input:** A header-only CSV succeeds with no alerts. An empty or malformed file is an error.
- **Output:** Alerts sort by date, numeric rule IDs, other IDs as text, then host. Whole-valued numbers omit `.0`.

## Assistant use and corrections

- **Prompts, in brief:** “Implement the PRD”; “use a CLI”; “let me load or paste each input separately”; “run it”;
  “find hidden edge cases”; “check behavior against the requirements.”
- **What went wrong:** An early version built a web UI instead of a CLI; Windows launch/input behavior also failed.
  Edge tests found gaps in parsing, duplicates, and alert re-arming.
- **What changed and why:** Removed the web UI, fixed CLI input/launch, and updated parsing, duplicate handling, and
  alert state to match the requirements. Added regression tests to verify the behavior.

## Limitations

- Host names must match exactly; unmatched hosts produce no alerts.
- Forecast/inode rules have no hysteresis and can alert again after a false-to-true transition.
- Only supplied history is evaluated; state is not retained between runs.
