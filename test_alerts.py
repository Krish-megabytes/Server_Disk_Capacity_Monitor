import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
import warnings

import alerts
from engine import (
    evaluate_alerts,
    load_rules,
    load_telemetry,
    parse_rules,
    parse_telemetry,
    run_engine,
    run_engine_text,
)


class MonitorTest(unittest.TestCase):
    def write_inputs(self, csv_text, rules):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        csv_path = root / "disk.csv"
        rules_path = root / "rules.json"
        csv_path.write_text(csv_text.strip() + "\n", encoding="utf-8")
        rules_path.write_text(json.dumps(rules), encoding="utf-8")
        return str(csv_path), str(rules_path)

    def run_csv(self, csv_text, rules):
        csv_path, rules_path = self.write_inputs(csv_text, rules)
        return evaluate_alerts(load_telemetry(csv_path), load_rules(rules_path))

    def test_out_of_order_reference_and_sorting(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-09-05,app-node-02,585,1000,54
2026-09-03,db-prod-01,850,1000,95
2026-09-03,app-node-02,500,1000,50
2026-09-08,app-node-02,665,1000,82
2026-09-04,app-node-02,545,1000,52
2026-09-06,db-prod-01,870,1000,96
"""
        rules = [
            {"id": "2", "host": "app-node-02", "type": "daily_growth_gb", "min_delta_gb": 40, "streak_days": 2},
            {"id": "1", "host": "db-prod-01", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3},
            {"id": "10", "host": "db-prod-01", "type": "utilization_pct", "threshold_pct": 87, "hysteresis_pct": 3},
        ]
        alerts_found = self.run_csv(csv_text, rules)
        self.assertEqual([item["rule_id"] for item in alerts_found], ["1", "2", "10"])

    def test_same_day_rule_sort_is_numeric_then_lexical(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,z,90,100,10
2026-01-01,a,90,100,10
"""
        rules = [
            {"id": "alpha", "host": "z", "type": "utilization_pct", "threshold_pct": 80},
            {"id": "10", "host": "a", "type": "utilization_pct", "threshold_pct": 80},
            {"id": "2", "host": "z", "type": "utilization_pct", "threshold_pct": 80},
            {"id": "2", "host": "a", "type": "utilization_pct", "threshold_pct": 80},
        ]
        found = self.run_csv(csv_text, rules)
        self.assertEqual(
            [(alert["rule_id"], alert["host"]) for alert in found],
            [("2", "a"), ("2", "z"), ("10", "a"), ("alpha", "z")],
        )

    def test_hysteresis_resets_only_strictly_below_boundary(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,h,850,1000,10
2026-01-02,h,820,1000,10
2026-01-03,h,819,1000,10
2026-01-04,h,860,1000,10
2026-01-05,h,860,1000,10
"""
        rule = [{"id": "1", "host": "h", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}]
        found = self.run_csv(csv_text, rule)
        dates = [item["date"].isoformat() for item in found]
        self.assertEqual(dates, ["2026-01-01", "2026-01-04"])

    def test_streak_latches_and_calendar_gaps_reset(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,h,100,1000,1
2026-01-02,h,150,1000,1
2026-01-03,h,200,1000,1
2026-01-04,h,250,1000,1
2026-01-06,h,300,1000,1
"""
        rule = [{"id": "2", "host": "h", "type": "daily_growth_gb", "min_delta_gb": 40, "streak_days": 2}]
        found = self.run_csv(csv_text, rule)
        self.assertEqual([item["date"].isoformat() for item in found], ["2026-01-03"])

    def test_growth_gap_does_not_count_as_a_streak_day(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,h,100,1000,10
2026-01-03,h,150,1000,10
2026-01-04,h,200,1000,10
"""
        rule = [{"id": "2", "host": "h", "type": "daily_growth_gb", "min_delta_gb": 40, "streak_days": 2}]
        self.assertEqual(self.run_csv(csv_text, rule), [])

    def test_duplicate_rows_collapse_or_resolve_with_one_warning(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,h,740,1000,10
2026-01-01,h,750,1000,10
2026-01-02,h,800,1000,20
"""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            hosts = parse_telemetry(csv_text)
        self.assertEqual(len(hosts["h"]), 1)
        self.assertEqual(hosts["h"][0]["date"].isoformat(), "2026-01-02")
        self.assertEqual(hosts["h"][0]["used_gb"], 800)
        self.assertEqual(len(caught), 1)
        self.assertIn("Dropping conflicting telemetry", str(caught[0].message))

    def test_identical_duplicate_collapses_silently(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,h,740,1000,10
2026-01-01,h,740.0,1000.0,10.0
"""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            hosts = parse_telemetry(csv_text)
        self.assertEqual(len(hosts["h"]), 1)
        self.assertEqual(caught, [])

    def test_inode_only_duplicate_conflict_keeps_disk_and_marks_inode_unknown(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,h,900,1000,40
2026-01-01,h,900.0,1000.0,41
"""
        rules = [{
            "id": "1",
            "host": "h",
            "type": "utilization_pct",
            "threshold_pct": 85,
            "hysteresis_pct": 0,
        }]
        csv_path, rules_path = self.write_inputs(csv_text, rules)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            hosts = load_telemetry(csv_path)
            parsed_rules = load_rules(rules_path)
        self.assertEqual(hosts["h"][0]["used_gb"], 900)
        self.assertIsNone(hosts["h"][0]["inode_pct"])
        self.assertEqual(len(evaluate_alerts(hosts, parsed_rules)), 1)
        self.assertEqual(len(caught), 1)
        self.assertIn("Conflicting inode_pct", str(caught[0].message))

    def test_days_to_full_flat_and_negative_growth(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,h,900,1000,10
2026-01-02,h,900,1000,10
2026-01-03,h,850,1000,10
2026-01-04,h,800,1000,10
2026-01-05,h,700,1000,10
"""
        rule = [{"id": "3", "host": "h", "type": "days_to_full", "lookback_days": 2, "max_days_left": 5}]
        self.assertEqual(self.run_csv(csv_text, rule), [])

    def test_days_to_full_does_not_evaluate_across_gap(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,h,100,1000,10
2026-01-10,h,190,1000,10
2026-01-11,h,280,1000,10
"""
        rule = [{"id": "3", "host": "h", "type": "days_to_full", "lookback_days": 2, "max_days_left": 10}]
        self.assertEqual(self.run_csv(csv_text, rule), [])

    def test_days_to_full_waits_for_a_consecutive_lookback_window(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,h,100,1000,10
2026-01-02,h,150,1000,10
2026-01-04,h,300,1000,10
2026-01-05,h,400,1000,10
2026-01-06,h,500,1000,10
"""
        rule = [{"id": "3", "host": "h", "type": "days_to_full", "lookback_days": 2, "max_days_left": 5}]
        found = self.run_csv(csv_text, rule)
        self.assertEqual([alert["date"].isoformat() for alert in found], ["2026-01-06"])

    def test_utilization_latch_survives_calendar_gaps(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,h,90,100,10
2026-01-10,h,90,100,10
2026-01-11,h,81,100,10
2026-01-12,h,85,100,10
"""
        rule = [{"id": "1", "host": "h", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}]
        found = self.run_csv(csv_text, rule)
        self.assertEqual(
            [alert["date"].isoformat() for alert in found],
            ["2026-01-01", "2026-01-12"],
        )

    def test_growth_exact_boundary_and_reset_rearms(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,h,0,1000,10
2026-01-02,h,40,1000,10
2026-01-03,h,80,1000,10
2026-01-04,h,119,1000,10
2026-01-05,h,159,1000,10
2026-01-06,h,199,1000,10
"""
        rule = [{"id": "2", "host": "h", "type": "daily_growth_gb", "min_delta_gb": 40, "streak_days": 2}]
        found = self.run_csv(csv_text, rule)
        self.assertEqual(
            [alert["date"].isoformat() for alert in found],
            ["2026-01-03", "2026-01-06"],
        )

    def test_disk_resize_uses_each_days_total_but_growth_uses_used_gb(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,h,80,100,10
2026-01-02,h,80,200,10
"""
        rules = [
            {"id": "1", "host": "h", "type": "utilization_pct", "threshold_pct": 75},
            {"id": "2", "host": "h", "type": "daily_growth_gb", "min_delta_gb": 1, "streak_days": 1},
        ]
        found = self.run_csv(csv_text, rules)
        self.assertEqual([(alert["rule_id"], alert["date"].isoformat()) for alert in found], [
            ("1", "2026-01-01"),
        ])

    def test_inode_divergence_fires_on_first_day_and_after_a_gap(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,h,100,1000,50
2026-01-02,h,200,1000,20
2026-01-04,h,200,1000,50
"""
        rule = [{"id": "4", "host": "h", "type": "inode_divergence", "min_gap_pct": 25}]
        found = self.run_csv(csv_text, rule)
        self.assertEqual(
            [alert["date"].isoformat() for alert in found],
            ["2026-01-01", "2026-01-04"],
        )

    def test_inode_unknown_rearms_without_hiding_disk_utilization(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,h,100,1000,50
2026-01-02,h,900,1000,NaN
2026-01-03,h,100,1000,50
"""
        rules = [
            {"id": "1", "host": "h", "type": "utilization_pct", "threshold_pct": 85},
            {"id": "4", "host": "h", "type": "inode_divergence", "min_gap_pct": 25},
        ]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            found = self.run_csv(csv_text, rules)
        self.assertEqual(
            [(alert["rule_id"], alert["date"].isoformat()) for alert in found],
            [("4", "2026-01-01"), ("1", "2026-01-02"), ("4", "2026-01-03")],
        )

    def test_empty_and_unmatched_inputs(self):
        csv_text = "date,host,used_gb,total_gb,inode_pct\n"
        found = self.run_csv(csv_text, [])
        self.assertEqual(found, [])
        found = self.run_csv(csv_text, [
            {"id": "1", "host": "missing", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}
        ])
        self.assertEqual(found, [])

    def test_bounds_validation(self):
        bad_rows = [
            "2026-01-01,h,10,0,50",
            "2026-01-01,h,-1,100,50",
        ]
        for row in bad_rows:
            with self.subTest(row=row):
                csv_text = "date,host,used_gb,total_gb,inode_pct\n" + row + "\n"
                csv_path, _ = self.write_inputs(csv_text, [])
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    hosts = load_telemetry(csv_path)
                self.assertEqual(hosts, {})
                self.assertEqual(len(caught), 1)

    def test_bad_rows_are_skipped_but_bad_inode_is_unknown(self):
        csv_text = """inode_pct,used_gb,date,total_gb,host,region
10,10,2026-02-30,100,h,x
10,10,2026-01-01,100,,x
10,,2026-01-01,100,h,x
10,NaN,2026-01-01,100,h,x
10,inf,2026-01-01,100,h,x
10,-1,2026-01-01,100,h,x
10,10,2026-01-01,0,h,x
NaN,120,2026-01-01,100,h,x
101,100,2026-01-02,100,x,x
"""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            hosts = parse_telemetry(csv_text)
        self.assertEqual(len(hosts["h"]), 1)
        self.assertEqual(hosts["h"][0]["used_gb"], 120)
        self.assertEqual(hosts["h"][0]["total_gb"], 100)
        self.assertIsNone(hosts["h"][0]["inode_pct"])
        self.assertIsNone(hosts["x"][0]["inode_pct"])
        self.assertEqual(len(caught), 10)
        rule = [{
            "id": "1",
            "host": "h",
            "type": "utilization_pct",
            "threshold_pct": 85,
        }]
        self.assertEqual(len(evaluate_alerts(hosts, parse_rules(json.dumps(rule)))), 1)

    def test_pasted_utf8_bom_is_accepted(self):
        csv_text = "\ufeffhost,inode_pct,date,total_gb,used_gb\nh,10,2026-01-01,1000,900\n"
        rules_text = '\ufeff[{"id":"1","host":"h","type":"utilization_pct","threshold_pct":85,"hysteresis_pct":3}]'
        found = run_engine_text(csv_text, rules_text)
        self.assertEqual([alert["rule_id"] for alert in found], ["1"])

    def test_bad_rules_are_skipped_default_hysteresis_and_duplicate_ids_run(self):
        rules_text = """[
          {"id":"same","host":"h","type":"utilization_pct","threshold_pct":40},
          {"id":"bad-bool","host":"h","type":"daily_growth_gb","min_delta_gb":true,"streak_days":1},
          {"id":"bad-nan","host":"h","type":"inode_divergence","min_gap_pct":NaN},
          {"id":"bad-type","host":"h","type":"unknown"},
          {"id":"same","host":"h","type":"inode_divergence","min_gap_pct":20},
          {"id":"same","host":"h","type":"inode_divergence","min_gap_pct":10}
        ]"""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            rules = parse_rules(rules_text)
        self.assertEqual(len(rules), 3)
        self.assertEqual(rules[0]["hysteresis_pct"], 0)
        self.assertEqual([rule["id"] for rule in rules], ["same", "same", "same"])
        self.assertEqual(len(caught), 6)

        csv_text = "date,host,used_gb,total_gb,inode_pct\n2026-01-01,h,50,100,80\n"
        found = self.run_csv(csv_text, rules)
        self.assertEqual(len(found), 3)
        self.assertEqual([alert["rule_id"] for alert in found], ["same", "same", "same"])

    def test_output_fields_that_break_pipe_format_are_skipped(self):
        csv_text = "date,host,used_gb,total_gb,inode_pct\n2026-01-01,h|x,90,100,10\n"
        rules = [{"id": "1", "host": "h|x", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}]
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.assertEqual(self.run_csv(csv_text, rules), [])
            self.assertEqual(
                parse_rules('[{"id":"1|x","host":"h","type":"inode_divergence","min_gap_pct":25}]'),
                [],
            )
        self.assertEqual(len(caught), 3)

    def test_alert_condition_preserves_decimal_precision(self):
        csv_text = "date,host,used_gb,total_gb,inode_pct\n2026-01-01,h,85.12345678901,100,10\n"
        rules = [{
            "id": "1",
            "host": "h",
            "type": "utilization_pct",
            "threshold_pct": 85.12345678901,
            "hysteresis_pct": 0,
        }]
        found = self.run_csv(csv_text, rules)
        self.assertEqual(found[0]["condition"], "utilization_pct >= 85.12345678901%")

    def test_malformed_utf8_files_report_value_error(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        csv_path = Path(directory.name) / "bad.csv"
        rules_path = Path(directory.name) / "bad.json"
        csv_path.write_bytes(b"\xff")
        rules_path.write_bytes(b"\xff")
        with self.assertRaisesRegex(ValueError, "not valid UTF-8"):
            load_telemetry(csv_path)
        with self.assertRaisesRegex(ValueError, "not valid UTF-8"):
            load_rules(rules_path)

    def test_cli_missing_args_and_success(self):
        self.assertEqual(alerts.main(["only.csv"]), 2)
        csv_path, rules_path = self.write_inputs(
            "date,host,used_gb,total_gb,inode_pct\n",
            [],
        )
        self.assertEqual(alerts.main([csv_path, rules_path]), 0)

    def test_file_cli_writes_nothing_when_no_alerts_trigger(self):
        csv_path, rules_path = self.write_inputs(
            "date,host,used_gb,total_gb,inode_pct\n2026-01-01,h,10,100,10",
            [{"id": "1", "host": "h", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}],
        )
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(alerts.main([csv_path, rules_path]), 0)
        self.assertEqual(stdout.getvalue(), "")

    def test_completely_empty_csv_is_an_error_but_header_only_is_success(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        csv_path = Path(directory.name) / "empty.csv"
        rules_path = Path(directory.name) / "rules.json"
        csv_path.write_text("", encoding="utf-8")
        rules_path.write_text("[]", encoding="utf-8")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(alerts.main([str(csv_path), str(rules_path)]), 1)
        self.assertIn("missing header", stderr.getvalue())

        csv_path.write_text("date,host,used_gb,total_gb,inode_pct\n", encoding="utf-8")
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(alerts.main([str(csv_path), str(rules_path)]), 0)
        self.assertEqual(stdout.getvalue(), "")

    @unittest.skipUnless(os.name == "nt", "Windows console launch behavior")
    def test_no_argument_run_opens_a_new_command_prompt(self):
        with patch.dict(os.environ, {alerts.CONSOLE_ENV: "0"}):
            with patch("alerts.subprocess.Popen") as popen:
                self.assertEqual(alerts.main([]), 0)
        command = popen.call_args.args[0]
        self.assertIn("/k", command)
        self.assertEqual(
            popen.call_args.kwargs["creationflags"],
            alerts.subprocess.CREATE_NEW_CONSOLE,
        )

    def test_interactive_mode_accepts_pasted_data(self):
        csv_text = """date,host,used_gb,total_gb,inode_pct
2026-01-01,h,900,1000,10
"""
        rules_text = json.dumps([
            {"id": "1", "host": "h", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}
        ])
        input_lines = [
            "2",
            *csv_text.splitlines(),
            "END",
            "2",
            rules_text,
            "END",
        ]
        with patch("builtins.input", side_effect=input_lines):
            output = []
            result = alerts.interactive_main(
                input_fn=lambda prompt="": input(prompt),
                output_fn=output.append,
            )
        self.assertEqual(result, 0)
        self.assertTrue(any("2026-01-01|1|h|" in line for line in output))

    def test_interactive_mode_chooses_sources_independently(self):
        csv_path, _ = self.write_inputs(
            "date,host,used_gb,total_gb,inode_pct\n2026-01-01,h,900,1000,10",
            [],
        )
        input_lines = [
            "1",
            csv_path,
            "2",
            '[{"id":"1","host":"h","type":"utilization_pct","threshold_pct":85,"hysteresis_pct":3}]',
            "END",
        ]
        with patch("builtins.input", side_effect=input_lines):
            output = []
            result = alerts.interactive_main(
                input_fn=lambda prompt="": input(prompt),
                output_fn=output.append,
            )
        self.assertEqual(result, 0)
        self.assertTrue(any("2026-01-01|1|h|" in line for line in output))

    def test_sample_files_match_expected_four_alerts(self):
        root = Path(__file__).parent
        alerts_found = run_engine(root / "disk_usage.csv", root / "rules.json")
        self.assertEqual(
            [
                "%s|%s|%s|%s" % (
                    alert["date"].isoformat(),
                    alert["rule_id"],
                    alert["host"],
                    alert["condition"],
                )
                for alert in alerts_found
            ],
            [
                "2026-09-03|1|db-prod-01|utilization_pct >= 85%",
                "2026-09-05|2|app-node-02|daily_growth_gb >= 40GB (2d)",
                "2026-09-06|3|db-prod-01|days_to_full <= 5d (4d)",
                "2026-09-08|4|app-node-02|inode_divergence >= 25%",
            ],
        )


if __name__ == "__main__":
    unittest.main()
