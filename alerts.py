import csv
import datetime
import io
import os
import subprocess
import sys
from dataclasses import dataclass

import engine
from engine import (
    evaluate_alerts as _evaluate_alerts,
    load_rules as _load_rules,
    load_telemetry as _load_telemetry,
    parse_rules as _parse_rules,
    parse_telemetry as _parse_telemetry,
    run_engine,
)


CONSOLE_ENV = "SERVER_DISK_MONITOR_IN_NEW_CONSOLE"
REQUIRED_COLUMNS = list(engine.REQUIRED_COLUMNS)


@dataclass(frozen=True)
class Day:
    date: datetime.date
    used_gb: float
    total_gb: float
    inode_pct: object


@dataclass(frozen=True)
class Alert:
    date: datetime.date
    rule_id: str
    host: str
    description: str


class InputError(ValueError):
    pass


def parse_number(text):
    if text is None:
        return None
    try:
        return engine._parse_number(text, "number", "input")
    except ValueError:
        return None


def parse_date(text):
    try:
        return engine._parse_iso_date(text or "", "input")
    except ValueError:
        return None


def parse_row(row, line_no, warn):
    where = "line %s" % line_no
    host = (row.get("host") or "").strip()
    if not host:
        warn("%s: blank host, row skipped" % where)
        return None
    try:
        engine._validate_output_field(host, "host", where)
    except ValueError as exc:
        warn("%s: %s, row skipped" % (where, exc))
        return None
    date = parse_date(row.get("date"))
    if date is None:
        warn("%s: bad date %r, row skipped" % (where, row.get("date")))
        return None
    used = parse_number(row.get("used_gb"))
    if used is None or used < 0:
        warn("%s: bad used_gb %r, row skipped" % (where, row.get("used_gb")))
        return None
    total = parse_number(row.get("total_gb"))
    if total is None or total <= 0:
        warn("%s: bad total_gb %r, row skipped" % (where, row.get("total_gb")))
        return None
    inode = parse_number(row.get("inode_pct"))
    if inode is None or not 0 <= inode <= 100:
        warn("%s: bad inode_pct %r, inode treated as unknown" % (where, row.get("inode_pct")))
        inode = None
    if used > total:
        warn("%s: used_gb %g > total_gb %g, kept" % (where, used, total))
    return host, Day(date, used, total, inode)


def dedupe(rows, warn):
    by_host_date = {}
    for host, day in rows:
        by_host_date.setdefault((host, day.date), set()).add(day)

    series = {}
    for (host, date), versions in by_host_date.items():
        day = next(iter(versions))
        if len(versions) > 1:
            if len({(entry.used_gb, entry.total_gb) for entry in versions}) > 1:
                warn("%s %s: conflicting rows, day dropped" % (host, date.isoformat()))
                continue
            warn("%s %s: conflicting inode_pct, inode treated as unknown" % (
                host, date.isoformat()))
            day = Day(date, day.used_gb, day.total_gb, None)
        series.setdefault(host, []).append(day)
    for days in series.values():
        days.sort(key=lambda day: day.date)
    return series


def parse_usage(lines, warn):
    text = lines.read() if hasattr(lines, "read") else "".join(lines)
    try:
        reader = csv.reader(io.StringIO(text, newline=""))
        header = next(reader, None)
        if header is None:
            raise InputError("disk usage file is empty (no header)")
        names = [name.lstrip("\ufeff").strip() for name in header]
        missing = [column for column in REQUIRED_COLUMNS if column not in names]
        if missing:
            raise InputError("disk usage file is missing column(s): %s" % ", ".join(missing))

        rows = []
        for fields in reader:
            if not any(field.strip() for field in fields):
                continue
            extra_fields = fields[len(names):]
            if len(fields) < len(names) or any(field.strip() for field in extra_fields):
                warn(
                    "line %s: expected %s fields, got %s, row skipped" %
                    (reader.line_num, len(names), len(fields))
                )
                continue
            parsed = parse_row(dict(zip(names, fields)), reader.line_num, warn)
            if parsed is not None:
                rows.append(parsed)
        return dedupe(rows, warn)
    except csv.Error as exc:
        raise InputError("malformed CSV: %s" % exc)


def parse_rules(text, warn):
    return _parse_rules(text, warn)


def evaluate_all(rules, series, warn):
    hosts = {
        host: [
            {
                "date": day.date,
                "host": host,
                "used_gb": day.used_gb,
                "total_gb": day.total_gb,
                "inode_pct": day.inode_pct,
            }
            for day in days
        ]
        for host, days in series.items()
    }
    for rule in rules:
        if not series.get(rule["host"]):
            warn("rule %s: no usable rows for host %r in disk usage data" % (
                rule["id"], rule["host"]))
    alerts = _evaluate_alerts(hosts, rules)
    return [
        Alert(alert["date"], alert["rule_id"], alert["host"], alert["condition"])
        for alert in alerts
    ]


def format_alert(alert):
    return "%s %s %s %s" % (
        alert.date.isoformat(),
        alert.rule_id,
        alert.host,
        alert.description,
    )


def fmt_num(value):
    return engine._format_number(value)


def _read_pasted_block(label, input_fn, output_fn):
    output_fn("Paste %s, then enter END on a line by itself:" % label)
    lines = []
    while True:
        line = input_fn()
        if line.strip() == "END":
            return "\n".join(lines)
        lines.append(line)


def interactive_main(input_fn=input, output_fn=print):
    output_fn("Server Disk Capacity Monitor")
    try:
        output_fn("\nDisk usage data")
        csv_method = input_fn("1) Load CSV file  2) Paste CSV [1/2]: ").strip()
        if csv_method == "1":
            csv_path = input_fn("Disk usage CSV path [disk_usage.csv]: ").strip() or "disk_usage.csv"
            hosts = _load_telemetry(csv_path)
        elif csv_method == "2":
            csv_text = _read_pasted_block("disk usage CSV", input_fn, output_fn)
            hosts = _parse_telemetry(csv_text)
        else:
            print("Error: choose 1 to load a CSV file or 2 to paste CSV data.", file=sys.stderr)
            return 2

        output_fn("\nAlert rules")
        rules_method = input_fn("1) Load rules JSON file  2) Paste rules JSON [1/2]: ").strip()
        if rules_method == "1":
            rules_path = input_fn("Rules JSON path [rules.json]: ").strip() or "rules.json"
            rules = _load_rules(rules_path)
        elif rules_method == "2":
            rules_text = _read_pasted_block("alert rules JSON", input_fn, output_fn)
            rules = _parse_rules(rules_text)
        else:
            print("Error: choose 1 to load a rules JSON file or 2 to paste rules JSON.", file=sys.stderr)
            return 2

        alerts = _evaluate_alerts(hosts, rules)
    except (ValueError, OSError, EOFError, KeyboardInterrupt) as exc:
        if isinstance(exc, (EOFError, KeyboardInterrupt)):
            print("\nInput cancelled.", file=sys.stderr)
        else:
            print("Error: %s" % exc, file=sys.stderr)
        return 1

    if not alerts:
        output_fn("No alerts triggered.")
        return 0
    for alert in alerts:
        output_fn("%s|%s|%s|%s" % (
            alert["date"].isoformat(),
            alert["rule_id"],
            alert["host"],
            alert["condition"],
        ))
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        if os.name == "nt" and os.environ.get(CONSOLE_ENV) != "1":
            script_path = os.path.abspath(__file__)
            command = '"%s" /k cd /d "%s" && %s' % (
                os.environ.get("COMSPEC", "cmd.exe"),
                os.path.dirname(script_path),
                subprocess.list2cmdline([sys.executable, script_path]),
            )
            child_env = os.environ.copy()
            child_env[CONSOLE_ENV] = "1"
            try:
                subprocess.Popen(
                    command,
                    env=child_env,
                    creationflags=subprocess.CREATE_NEW_CONSOLE,
                )
            except OSError as exc:
                print("Error: could not open Command Prompt: %s" % exc, file=sys.stderr)
                return 1
            return 0
        return interactive_main()
    if len(argv) != 2:
        print(
            "Usage: python alerts.py [<disk_usage.csv> <rules.json>]",
            file=sys.stderr,
        )
        return 2

    try:
        alerts = run_engine(
            argv[0],
            argv[1],
            lambda message: print("warning: %s" % message, file=sys.stderr),
        )
    except (ValueError, OSError) as exc:
        print("Error: %s" % exc, file=sys.stderr)
        return 1

    for alert in alerts:
        print("%s|%s|%s|%s" % (
            alert["date"].isoformat(),
            alert["rule_id"],
            alert["host"],
            alert["condition"],
        ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
