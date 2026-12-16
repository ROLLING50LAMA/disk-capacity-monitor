"""Tests for the Server Disk Capacity Monitor CLI and rule engine."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

import alerts  # noqa: E402


def run_eval(csv_text: str, rules_obj: object) -> list[str]:
    """Helper to write temp CSV/JSON files and return formatted alert lines."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        csv_path = tmp_path / "disk.csv"
        rules_path = tmp_path / "rules.json"
        csv_path.write_text(csv_text, encoding="utf-8")
        rules_path.write_text(json.dumps(rules_obj), encoding="utf-8")
        snapshots = alerts.load_snapshots(csv_path)
        rules = alerts.load_rules(rules_path)
        return [a.format_line() for a in alerts.evaluate_alerts(snapshots, rules)]


class EndToEndCLITests(unittest.TestCase):
    def test_sample_files_match_brief_output_even_when_shuffled(self) -> None:
        sample_csv = PROJECT_DIR / "sample_disk_usage.csv"
        sample_rules = PROJECT_DIR / "sample_rules.json"

        # Shuffle the sample CSV rows (keeping header) to verify order independence.
        lines = sample_csv.read_text(encoding="utf-8").splitlines()
        header, rows = lines[0], lines[1:]
        shuffled = "\n".join([header] + list(reversed(rows))) + "\n"

        with tempfile.TemporaryDirectory() as tmp:
            shuffled_csv = Path(tmp) / "shuffled.csv"
            shuffled_csv.write_text(shuffled, encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(PROJECT_DIR / "alerts.py"), str(shuffled_csv), str(sample_rules)],
                capture_output=True,
                text=True,
                check=False,
            )

        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(
            proc.stdout.splitlines(),
            [
                "2026-09-03 1 db-prod-01 utilization_pct >= 85%",
                "2026-09-05 2 app-node-02 daily_growth_gb >= 40GB (2d)",
                "2026-09-06 3 db-prod-01 days_to_full <= 5d (4d)",
                "2026-09-08 4 app-node-02 inode_divergence >= 25%",
            ],
        )


class UtilizationPctTests(unittest.TestCase):
    def test_hysteresis_and_strictly_below_reset(self) -> None:
        csv_text = "\n".join(
            [
                "date,host,used_gb,total_gb,inode_pct",
                "2026-09-01,h1,850,1000,10",  # 85.0% -> fires (>= 85)
                "2026-09-02,h1,900,1000,10",  # 90.0% -> still active, no re-fire
                "2026-09-03,h1,820,1000,10",  # 82.0% == 85 - 3 -> NOT strictly below, stays active
                "2026-09-04,h1,860,1000,10",  # 86.0% -> must NOT re-fire
                "2026-09-05,h1,819,1000,10",  # 81.9% < 82 -> resets
                "2026-09-06,h1,850,1000,10",  # 85.0% -> re-fires
            ]
        )
        rules = [
            {
                "id": "u1",
                "host": "h1",
                "type": "utilization_pct",
                "threshold_pct": 85,
                "hysteresis_pct": 3,
            }
        ]
        self.assertEqual(
            run_eval(csv_text, rules),
            [
                "2026-09-01 u1 h1 utilization_pct >= 85%",
                "2026-09-06 u1 h1 utilization_pct >= 85%",
            ],
        )

    def test_exact_decimal_boundary_avoids_float_error(self) -> None:
        # In IEEE-754 float, (580 / 1000 * 100) == 57.99999999999999 < 58.
        csv_text = "\n".join(
            [
                "date,host,used_gb,total_gb,inode_pct",
                "2026-09-01,h1,580,1000,10",
            ]
        )
        rules = [
            {
                "id": "u1",
                "host": "h1",
                "type": "utilization_pct",
                "threshold_pct": 58,
                "hysteresis_pct": 2,
            }
        ]
        self.assertEqual(
            run_eval(csv_text, rules),
            ["2026-09-01 u1 h1 utilization_pct >= 58%"],
        )


class DailyGrowthGbTests(unittest.TestCase):
    def test_streak_fires_once_breaks_and_refires(self) -> None:
        csv_text = "\n".join(
            [
                "date,host,used_gb,total_gb,inode_pct",
                "2026-09-01,h1,100,1000,10",
                "2026-09-02,h1,140,1000,10",  # +40 (streak 1)
                "2026-09-03,h1,185,1000,10",  # +45 (streak 2 -> fires)
                "2026-09-04,h1,240,1000,10",  # +55 (streak 3 -> still active, no re-fire)
                "2026-09-05,h1,250,1000,10",  # +10 (streak broken)
                "2026-09-06,h1,290,1000,10",  # +40 (streak 1)
                "2026-09-07,h1,330,1000,10",  # +40 (streak 2 -> re-fires)
            ]
        )
        rules = [
            {
                "id": "g1",
                "host": "h1",
                "type": "daily_growth_gb",
                "min_delta_gb": 40,
                "streak_days": 2,
            }
        ]
        self.assertEqual(
            run_eval(csv_text, rules),
            [
                "2026-09-03 g1 h1 daily_growth_gb >= 40GB (2d)",
                "2026-09-07 g1 h1 daily_growth_gb >= 40GB (2d)",
            ],
        )

    def test_missing_day_breaks_consecutive_day_streak(self) -> None:
        csv_text = "\n".join(
            [
                "date,host,used_gb,total_gb,inode_pct",
                "2026-09-01,h1,100,1000,10",
                "2026-09-02,h1,145,1000,10",  # +45 (streak 1)
                # 2026-09-03 missing!
                "2026-09-04,h1,245,1000,10",  # gap=2d -> cannot verify daily growth, streak resets
                "2026-09-05,h1,290,1000,10",  # +45 (streak 1)
                "2026-09-06,h1,335,1000,10",  # +45 (streak 2 -> fires)
            ]
        )
        rules = [
            {
                "id": "g1",
                "host": "h1",
                "type": "daily_growth_gb",
                "min_delta_gb": 40,
                "streak_days": 2,
            }
        ]
        self.assertEqual(
            run_eval(csv_text, rules),
            ["2026-09-06 g1 h1 daily_growth_gb >= 40GB (2d)"],
        )

    def test_streak_days_one(self) -> None:
        csv_text = "\n".join(
            [
                "date,host,used_gb,total_gb,inode_pct",
                "2026-09-01,h1,100,1000,10",
                "2026-09-02,h1,140,1000,10",  # +40 -> fires
                "2026-09-03,h1,185,1000,10",  # +45 -> still active, no re-fire
                "2026-09-04,h1,190,1000,10",  # +5 -> resets
                "2026-09-05,h1,230,1000,10",  # +40 -> re-fires
            ]
        )
        rules = [
            {
                "id": "g1",
                "host": "h1",
                "type": "daily_growth_gb",
                "min_delta_gb": 40,
                "streak_days": 1,
            }
        ]
        self.assertEqual(
            run_eval(csv_text, rules),
            [
                "2026-09-02 g1 h1 daily_growth_gb >= 40GB (1d)",
                "2026-09-05 g1 h1 daily_growth_gb >= 40GB (1d)",
            ],
        )


class DaysToFullTests(unittest.TestCase):
    def test_waits_for_lookback_transitions_and_ignores_non_positive_growth(self) -> None:
        csv_text = "\n".join(
            [
                "date,host,used_gb,total_gb,inode_pct",
                "2026-09-01,h1,740,1000,10",
                "2026-09-02,h1,790,1000,10",  # 1 transition
                "2026-09-03,h1,865,1000,10",  # 2 transitions: even though 135/62.5 <= 5, <4 transitions
                "2026-09-04,h1,700,1000,10",  # 3 transitions (cleanup)
                "2026-09-05,h1,700,1000,10",  # 4 transitions: avg=(700-740)/4 = -10 <= 0 -> no fire
                "2026-09-06,h1,850,1000,10",  # avg=(850-790)/4 = 15, rem=150, 150/15=10 > 5 -> no fire
                "2026-09-07,h1,945,1000,10",  # avg=(945-865)/4 = 20, rem=55, 55/20=2.75 <= 5 -> fires
                "2026-09-08,h1,960,1000,10",  # still <= 5 -> no re-fire
            ]
        )
        rules = [
            {
                "id": "d1",
                "host": "h1",
                "type": "days_to_full",
                "lookback_days": 4,
                "max_days_left": 5,
            }
        ]
        self.assertEqual(
            run_eval(csv_text, rules),
            ["2026-09-07 d1 h1 days_to_full <= 5d (4d)"],
        )

    def test_date_gap_in_lookback_divides_by_elapsed_days(self) -> None:
        csv_text = "\n".join(
            [
                "date,host,used_gb,total_gb,inode_pct",
                "2026-09-01,h1,500,1000,10",
                # 2026-09-02 missing (3 calendar days total for 2 transitions)
                "2026-09-03,h1,600,1000,10",
                "2026-09-04,h1,650,1000,10",  # growth=150 over 3 days => 50/day; rem=350 => 7d > 5d
                "2026-09-05,h1,800,1000,10",  # growth=200 over 2 days => 100/day; rem=200 => 2d <= 5d
            ]
        )
        rules = [
            {
                "id": "d1",
                "host": "h1",
                "type": "days_to_full",
                "lookback_days": 2,
                "max_days_left": 5,
            }
        ]
        self.assertEqual(
            run_eval(csv_text, rules),
            ["2026-09-05 d1 h1 days_to_full <= 5d (2d)"],
        )

    def test_recovery_allows_refire_and_exact_boundary_fires(self) -> None:
        csv_text = "\n".join(
            [
                "date,host,used_gb,total_gb,inode_pct",
                "2026-09-01,h1,700,1000,10",
                "2026-09-02,h1,750,1000,10",  # +50
                "2026-09-03,h1,800,1000,10",  # avg=50, rem=200 => 200/50 = 4 <= 4 -> fires
                "2026-09-04,h1,500,1000,10",  # cleanup -> avg < 0 -> resets
                "2026-09-05,h1,600,1000,10",  # avg=(600-800)/2 = -100 <= 0 -> no fire
                "2026-09-06,h1,800,1000,10",  # avg=(800-500)/2 = 150, rem=200 => 1.33 <= 4 -> re-fires
            ]
        )
        rules = [
            {
                "id": "d1",
                "host": "h1",
                "type": "days_to_full",
                "lookback_days": 2,
                "max_days_left": 4,
            }
        ]
        self.assertEqual(
            run_eval(csv_text, rules),
            [
                "2026-09-03 d1 h1 days_to_full <= 4d (2d)",
                "2026-09-06 d1 h1 days_to_full <= 4d (2d)",
            ],
        )


class InodeDivergenceTests(unittest.TestCase):
    def test_requires_previous_day_below_threshold_and_handles_float_edge(self) -> None:
        # On day 1 gap is already >= 25 -> must NOT fire.
        # On day 2 gap drops to 20 (< 25).
        # On day 3: used_gb=560/1000 (float 56.00000000000001) and inode=81.0 => exact gap 25.0 -> fires!
        # On day 4: gap stays 25.0 -> must NOT re-fire.
        csv_text = "\n".join(
            [
                "date,host,used_gb,total_gb,inode_pct",
                "2026-09-01,h1,500,1000,80.0",  # gap 30 >= 25 on day 1 -> no fire
                "2026-09-02,h1,500,1000,70.0",  # gap 20 < 25
                "2026-09-03,h1,560,1000,81.0",  # exact gap 25 >= 25 -> fires
                "2026-09-04,h1,560,1000,81.0",  # previous day was 25 (not < 25) -> no fire
            ]
        )
        rules = [
            {
                "id": "i1",
                "host": "h1",
                "type": "inode_divergence",
                "min_gap_pct": 25,
            }
        ]
        self.assertEqual(
            run_eval(csv_text, rules),
            ["2026-09-03 i1 h1 inode_divergence >= 25%"],
        )

    def test_recovers_and_refires_on_second_crossing(self) -> None:
        csv_text = "\n".join(
            [
                "date,host,used_gb,total_gb,inode_pct",
                "2026-09-01,h1,500,1000,60.0",  # gap 10
                "2026-09-02,h1,500,1000,76.0",  # gap 26 -> fires
                "2026-09-03,h1,600,1000,76.0",  # gap 16 < 25 -> resets
                "2026-09-04,h1,600,1000,86.0",  # gap 26 -> re-fires
            ]
        )
        rules = [
            {
                "id": "i1",
                "host": "h1",
                "type": "inode_divergence",
                "min_gap_pct": 25,
            }
        ]
        self.assertEqual(
            run_eval(csv_text, rules),
            [
                "2026-09-02 i1 h1 inode_divergence >= 25%",
                "2026-09-04 i1 h1 inode_divergence >= 25%",
            ],
        )


class RealDataAndValidationTests(unittest.TestCase):
    def test_messy_csv_extra_columns_bom_and_natural_rule_id_sort(self) -> None:
        csv_text = (
            "\ufeffhost , total_gb , date , extra_col , used_gb , inode_pct\r\n"
            "\r\n"
            " h1 , 1000 , 2026-09-01 , ignored , 900 , 10 \r\n"
            " h1 , 1000 , 2026-09-01 , ignored , 900 , 10 \r\n"  # identical duplicate
        )
        rules = [
            {"id": "10", "host": "h1", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3},
            {"id": "2", "host": "h1", "type": "utilization_pct", "threshold_pct": 80, "hysteresis_pct": 3},
            {"id": "99", "host": "missing-host", "type": "utilization_pct", "threshold_pct": 50, "hysteresis_pct": 1},
        ]
        self.assertEqual(
            run_eval(csv_text, rules),
            [
                "2026-09-01 2 h1 utilization_pct >= 80%",
                "2026-09-01 10 h1 utilization_pct >= 85%",
            ],
        )

    def test_empty_inputs_emit_nothing(self) -> None:
        self.assertEqual(run_eval("date,host,used_gb,total_gb,inode_pct\n", []), [])

    def test_conflicting_duplicate_snapshot_raises(self) -> None:
        csv_text = "\n".join(
            [
                "date,host,used_gb,total_gb,inode_pct",
                "2026-09-01,h1,500,1000,50",
                "2026-09-01,h1,600,1000,50",
            ]
        )
        with self.assertRaises(ValueError):
            run_eval(csv_text, [])

    def test_zero_total_gb_and_unknown_rule_fail_cleanly(self) -> None:
        with self.assertRaises(ValueError):
            run_eval("date,host,used_gb,total_gb,inode_pct\n2026-09-01,h1,10,0,10\n", [])
        with self.assertRaises(ValueError):
            run_eval(
                "date,host,used_gb,total_gb,inode_pct\n2026-09-01,h1,10,100,10\n",
                [{"id": "1", "host": "h1", "type": "bogus_rule"}],
            )

    def test_cli_exits_nonzero_on_invalid_input(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(PROJECT_DIR / "alerts.py"), "nonexistent.csv", "nonexistent.json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")
        self.assertIn("Error:", proc.stderr)


if __name__ == "__main__":
    unittest.main()
