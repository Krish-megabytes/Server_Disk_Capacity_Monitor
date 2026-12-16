# Server Disk Capacity Monitor

Reads daily disk/inode snapshots (CSV), evaluates capacity rules (JSON), and prints one line per alert.

## Run
Python 3.8+, standard library only; nothing else to install.

    python alerts.py disk_usage.csv rules.json
    python -m unittest -v

The included files run as-is; replace their paths with your CSV and JSON files. Alerts go to stdout as
`date|rule_id|host|condition`; warnings/errors go to stderr. Exit codes: 0 success, 1 unusable input file,
2 incorrect arguments. Running `python alerts.py` without arguments starts the interactive file-or-paste flow.

## Decisions (D1-D13)
Principle: reject invalid required data, preserve usable disk data when inode data is unknown, and keep
doubtful-but-possible values with a warning.

| ID | Choice |
|---|---|
| D1 | Calendar gaps break growth streaks and forecast/inode chains. |
| D2 | Identical parsed host/day rows collapse; conflicting disk rows drop that day with a warning. |
| D3 | Inode divergence starts armed and can fire on its first evaluable day, including after a gap. |
| D4 | Forecast needs `lookback_days` transitions across `lookback_days + 1` consecutive days. |
| D5 | Rules alert on false-to-true edges; gaps or unevaluable conditions re-arm them. Utilization alone has hysteresis, which survives gaps. |
| D6 | Growth alerts once per unbroken run when the streak reaches its configured length; equality meets the minimum. |
| D7 | Dates are strict `YYYY-MM-DD`; invalid required values skip a row. Invalid inode becomes unknown; `used_gb > total_gb` is kept with a warning. Header names and UTF-8 BOMs are supported. |
| D8 | Resized disks need no special case: each day's capacity is used; growth compares `used_gb`. |
| D9 | Invalid rules are skipped with warnings. Missing `hysteresis_pct` defaults to 0; distinct rules sharing an ID all run. |
| D10 | Alerts sort by date, numeric IDs numerically, then other IDs as text, then host. |
| D11 | Numbers use shortest practical form (`85.0` prints as `85`). |
| D12 | Header-only CSV succeeds with no alerts; an empty/malformed file fails. |
| D13 | Inode-only duplicate conflicts preserve disk data and set inode usage unknown, with a warning. |

## Assistant use and corrections
Prompts, in brief: implement the PRD; switch to a terminal CLI; allow file or paste input separately for telemetry
and rules; run it; explore deep edge cases; compare against a friend's implementation and tests. The assistant first
took a web-UI direction, and its initial Windows launch/input flow did not meet the CLI requirement. Edge tests also
exposed parsing, duplicate-row, and alert re-arming gaps. I removed the web UI, fixed the CLI and engine behavior to
match the decisions above, and added regression tests. I checked the sample output and ran both the project's tests
and the friend's 58-test suite.

## Limitations
Host names must match exactly; unmatched hosts produce no alerts. Forecast and inode rules have no hysteresis;
if a condition becomes false and later true, they can alert again. The monitor evaluates only the supplied history
and does not retain alert state between runs.
