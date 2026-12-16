import csv
import io
import json
import math
import warnings
from datetime import datetime
from pathlib import Path


REQUIRED_COLUMNS = ("date", "host", "used_gb", "total_gb", "inode_pct")
EPS = 1e-9


def _parse_number(value, field, context):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("Invalid %s in %s: %r" % (field, context, value))
    if not math.isfinite(number):
        raise ValueError("Invalid %s in %s: must be finite" % (field, context))
    return number


def _parse_rule_number(value, field, context):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Invalid %s in %s: expected a JSON number" % (field, context))
    try:
        number = float(value)
    except (OverflowError, ValueError):
        raise ValueError("Invalid %s in %s: must be finite" % (field, context))
    if not math.isfinite(number):
        raise ValueError("Invalid %s in %s: must be finite" % (field, context))
    return number


def _warn(message, callback=None):
    if callback is not None:
        callback(message)
    else:
        warnings.warn(message, RuntimeWarning, stacklevel=2)


def _parse_iso_date(value, context):
    value = value.strip()
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("Invalid date in %s: %r (expected YYYY-MM-DD)" % (context, value))
    if parsed.isoformat() != value:
        raise ValueError("Invalid date in %s: %r (expected YYYY-MM-DD)" % (context, value))
    return parsed


def load_telemetry(path, warn=None):
    """Read and validate telemetry CSV, grouped and chronologically sorted by host."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("CSV file '%s' is not valid UTF-8: %s" % (path, exc))
    except OSError as exc:
        raise ValueError("Cannot read CSV file '%s': %s" % (path, exc))
    return parse_telemetry(text, warn)


def parse_telemetry(text, warn=None):
    text = text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text, newline=""))
    if reader.fieldnames is None:
        raise ValueError("Malformed CSV: missing header")
    normalized = [name.strip().lower() for name in reader.fieldnames]
    if len(set(normalized)) != len(normalized):
        raise ValueError("Malformed CSV header: duplicate column names")
    if not set(REQUIRED_COLUMNS).issubset(normalized):
        raise ValueError(
            "Malformed CSV header: required columns are date,host,used_gb,total_gb,inode_pct"
        )
    reader.fieldnames = normalized

    rows_by_host_date = {}
    try:
        for line_number, row in enumerate(reader, start=2):
            context = "CSV line %d" % line_number
            extra_fields = row.get(None, [])
            if any(value.strip() for value in extra_fields):
                _warn("Skipping %s: extra CSV fields" % context, warn)
                continue
            stripped = {
                key: (value.strip() if value is not None else "")
                for key, value in row.items()
                if key is not None
            }
            try:
                date = _parse_iso_date(stripped.get("date", ""), context)
                host = stripped.get("host", "")
                if not host:
                    raise ValueError("host is empty")
                _validate_output_field(host, "host", context)
                used = _parse_number(stripped.get("used_gb"), "used_gb", context)
                total = _parse_number(stripped.get("total_gb"), "total_gb", context)
                if total <= 0:
                    raise ValueError("Invalid total_gb: must be greater than 0")
                if used < 0:
                    raise ValueError("Invalid used_gb: must be greater than or equal to 0")
            except ValueError as exc:
                _warn("Skipping %s: %s" % (context, exc), warn)
                continue

            inode = None
            inode_value = stripped.get("inode_pct")
            inode_invalid = True
            if inode_value:
                try:
                    parsed_inode = _parse_number(inode_value, "inode_pct", context)
                    if 0 <= parsed_inode <= 100:
                        inode = parsed_inode
                        inode_invalid = False
                except ValueError:
                    pass
            if used > total:
                _warn(
                    "%s: used_gb %s > total_gb %s, kept" %
                    (context, _format_number(used), _format_number(total)),
                    warn,
                )

            rows_by_host_date.setdefault((host, date), []).append({
                "date": date,
                "host": host,
                "used_gb": used,
                "total_gb": total,
                "inode_pct": inode,
                "inode_invalid": inode_invalid,
            })
    except csv.Error as exc:
        raise ValueError("Malformed CSV: %s" % exc)

    hosts = {}
    for (host, date), duplicates in rows_by_host_date.items():
        disk_values = {(row["used_gb"], row["total_gb"]) for row in duplicates}
        if len(disk_values) > 1:
            _warn(
                "Dropping conflicting telemetry for host %r on %s" %
                (host, date.isoformat()),
                warn,
            )
            continue

        inode_values = {row["inode_pct"] for row in duplicates}
        if len(inode_values) > 1:
            _warn(
                "Conflicting inode_pct values for host %r on %s; treating inode as unknown" %
                (host, date.isoformat()),
                warn,
            )
            inode = None
        else:
            inode = next(iter(inode_values))
            if inode is None and len(duplicates) == 1 and duplicates[0]["inode_invalid"]:
                _warn(
                    "Invalid inode_pct for host %r on %s; treating inode as unknown" %
                    (host, date.isoformat()),
                    warn,
                )

        row = duplicates[0]
        hosts.setdefault(host, []).append({
            "date": date,
            "host": host,
            "used_gb": row["used_gb"],
            "total_gb": row["total_gb"],
            "inode_pct": inode,
        })

    for snapshots in hosts.values():
        snapshots.sort(key=lambda snapshot: snapshot["date"])
    return hosts


def load_rules(path, warn=None):
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("Rules file '%s' is not valid UTF-8: %s" % (path, exc))
    except OSError as exc:
        raise ValueError("Cannot read rules file '%s': %s" % (path, exc))
    return parse_rules(text, warn)


def parse_rules(text, warn=None):
    text = text.lstrip("\ufeff")
    try:
        rules = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("Malformed JSON: %s" % exc)
    if not isinstance(rules, list):
        raise ValueError("Invalid rules JSON: root must be a JSON array")

    validated = []
    for index, rule in enumerate(rules):
        context = "rule at index %d" % index
        try:
            if not isinstance(rule, dict):
                raise ValueError("expected an object")
            if "id" not in rule or "host" not in rule or "type" not in rule:
                raise ValueError("id, host, and type are required")
            raw_id = rule["id"]
            if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
                raise ValueError("id must be a string or integer")
            host = rule["host"]
            rule_type = rule["type"]
            if not isinstance(host, str) or not host.strip():
                raise ValueError("host must be a non-empty string")
            if not isinstance(rule_type, str) or not rule_type.strip():
                raise ValueError("type must be a non-empty string")
            item = {
                "id": str(raw_id).strip(),
                "host": host.strip(),
                "type": rule_type.strip(),
            }
            if not item["id"]:
                raise ValueError("id must not be empty")
            _validate_output_field(item["id"], "id", context)
            _validate_output_field(item["host"], "host", context)

            if item["type"] == "utilization_pct":
                threshold = _parse_rule_number(rule.get("threshold_pct"), "threshold_pct", context)
                if "hysteresis_pct" not in rule:
                    _warn("hysteresis_pct missing, using 0", warn)
                hysteresis = _parse_rule_number(rule.get("hysteresis_pct", 0), "hysteresis_pct", context)
                if threshold < 0 or threshold > 100:
                    raise ValueError("threshold_pct must be between 0 and 100")
                if hysteresis < 0 or hysteresis > threshold:
                    raise ValueError("hysteresis_pct must be between 0 and threshold_pct")
                item.update(threshold_pct=threshold, hysteresis_pct=hysteresis)
            elif item["type"] == "daily_growth_gb":
                minimum = _parse_rule_number(rule.get("min_delta_gb"), "min_delta_gb", context)
                streak = rule.get("streak_days")
                streak_number = _parse_rule_number(streak, "streak_days", context)
                if not streak_number.is_integer() or streak_number < 1:
                    raise ValueError("streak_days must be a whole number >= 1")
                if minimum < 0:
                    raise ValueError("min_delta_gb must be >= 0")
                item.update(min_delta_gb=minimum, streak_days=int(streak_number))
            elif item["type"] == "days_to_full":
                lookback = rule.get("lookback_days")
                maximum = _parse_rule_number(rule.get("max_days_left"), "max_days_left", context)
                lookback_number = _parse_rule_number(lookback, "lookback_days", context)
                if not lookback_number.is_integer() or lookback_number < 1:
                    raise ValueError("lookback_days must be a whole number >= 1")
                if maximum < 0:
                    raise ValueError("max_days_left must be >= 0")
                item.update(lookback_days=int(lookback_number), max_days_left=maximum)
            elif item["type"] == "inode_divergence":
                minimum = _parse_rule_number(rule.get("min_gap_pct"), "min_gap_pct", context)
                if minimum < 0 or minimum > 100:
                    raise ValueError("min_gap_pct must be between 0 and 100")
                item.update(min_gap_pct=minimum)
            else:
                raise ValueError("unknown rule type %r" % item["type"])
            if item in validated:
                continue
            if any(existing["id"] == item["id"] for existing in validated):
                _warn("rule %s: id used by more than one rule, running all of them" % item["id"], warn)
            validated.append(item)
        except (OverflowError, TypeError, ValueError) as exc:
            _warn("Skipping invalid %s: %s" % (context, exc), warn)
    return validated


def _format_number(value):
    number = float(value)
    if number.is_integer() and abs(number) < 1e16:
        return str(int(number))
    return repr(number)


def _validate_output_field(value, field, context):
    if any(character in value for character in "|\r\n"):
        raise ValueError(
            "Invalid %s in %s: pipe and newline characters are not allowed" %
            (field, context)
        )


def _rule_sort_key(alert):
    rule_id = alert["rule_id"]
    if rule_id.isdigit():
        return (0, int(rule_id), "")
    return (1, 0, rule_id)


def evaluate_alerts(hosts, rules):
    alerts = []

    for rule in rules:
        snapshots = hosts.get(rule["host"], [])
        rule_type = rule["type"]

        if rule_type == "utilization_pct":
            state = "DISARMED"
            threshold = rule["threshold_pct"]
            reset_level = threshold - rule["hysteresis_pct"]
            for snapshot in snapshots:
                pct = snapshot["used_gb"] / snapshot["total_gb"] * 100.0
                if state == "DISARMED":
                    if pct >= threshold - EPS:
                        alerts.append({
                            "date": snapshot["date"],
                            "rule_id": rule["id"],
                            "host": rule["host"],
                            "condition": "utilization_pct >= %s%%" % _format_number(threshold),
                        })
                        state = "ARMED"
                elif pct < reset_level - EPS:
                    state = "DISARMED"

        elif rule_type == "daily_growth_gb":
            streak = 0
            for index in range(1, len(snapshots)):
                previous = snapshots[index - 1]
                current = snapshots[index]
                if (current["date"] - previous["date"]).days != 1:
                    streak = 0
                    continue
                delta = current["used_gb"] - previous["used_gb"]
                if delta >= rule["min_delta_gb"] - EPS:
                    streak += 1
                    if streak == rule["streak_days"]:
                        alerts.append({
                            "date": current["date"],
                            "rule_id": rule["id"],
                            "host": rule["host"],
                            "condition": "daily_growth_gb >= %sGB (%sd)" % (
                                _format_number(rule["min_delta_gb"]), rule["streak_days"]),
                        })
                else:
                    streak = 0

        elif rule_type == "days_to_full":
            lookback = rule["lookback_days"]
            previously_triggered = False
            for index in range(lookback, len(snapshots)):
                first_snapshot = snapshots[index - lookback]
                current = snapshots[index]
                window = snapshots[index - lookback:index + 1]
                if any(
                    (window[offset]["date"] - window[offset - 1]["date"]).days != 1
                    for offset in range(1, len(window))
                ):
                    previously_triggered = False
                    continue
                average_growth = (
                    current["used_gb"] - first_snapshot["used_gb"]
                ) / lookback
                if average_growth <= 0:
                    previously_triggered = False
                    continue
                remaining = current["total_gb"] - current["used_gb"]
                days_left = remaining / average_growth
                triggered = days_left <= rule["max_days_left"] + EPS
                if triggered and not previously_triggered:
                    alerts.append({
                        "date": current["date"],
                        "rule_id": rule["id"],
                        "host": rule["host"],
                        "condition": "days_to_full <= %sd (%sd)" % (
                            _format_number(rule["max_days_left"]), lookback),
                    })
                previously_triggered = triggered

        elif rule_type == "inode_divergence":
            previous_date = None
            previous_active = False
            for current in snapshots:
                consecutive = (
                    previous_date is not None
                    and (current["date"] - previous_date).days == 1
                )
                if not consecutive:
                    previous_active = False
                if current["inode_pct"] is None:
                    previous_date = current["date"]
                    previous_active = False
                    continue
                current_pct = current["used_gb"] / current["total_gb"] * 100.0
                current_gap = current["inode_pct"] - current_pct
                active = current_gap >= rule["min_gap_pct"] - EPS
                if active and not previous_active:
                    alerts.append({
                        "date": current["date"],
                        "rule_id": rule["id"],
                        "host": rule["host"],
                        "condition": "inode_divergence >= %s%%" % _format_number(rule["min_gap_pct"]),
                    })
                previous_date = current["date"]
                previous_active = active

    alerts.sort(key=lambda alert: (
        alert["date"],
        _rule_sort_key(alert),
        alert["host"],
    ))
    return alerts


def run_engine(csv_path, rules_path, warn=None):
    hosts = load_telemetry(csv_path, warn)
    rules = load_rules(rules_path, warn)
    return evaluate_alerts(hosts, rules)


def run_engine_text(csv_text, rules_text):
    return evaluate_alerts(parse_telemetry(csv_text), parse_rules(rules_text))


# Concise compatibility aliases for callers that prefer explicit names.
parse_csv = load_telemetry
