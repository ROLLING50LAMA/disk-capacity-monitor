"""Server Disk Capacity Monitor CLI.

Reads daily disk and inode usage snapshots from a CSV file, evaluates
capacity exhaustion rules from a JSON configuration file, and prints
alerts ordered by date and rule id.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
from dataclasses import dataclass
from fractions import Fraction
import json
from pathlib import Path
import re
import sys
from typing import Any


REQUIRED_CSV_COLUMNS = ("date", "host", "used_gb", "total_gb", "inode_pct")


@dataclass(frozen=True)
class Snapshot:
    """Single daily disk and inode usage observation for a host."""

    date: dt.date
    host: str
    used_gb: Fraction
    total_gb: Fraction
    inode_pct: Fraction

    @property
    def disk_util_pct(self) -> Fraction:
        return (self.used_gb / self.total_gb) * 100

    @property
    def remaining_gb(self) -> Fraction:
        return self.total_gb - self.used_gb


@dataclass(frozen=True)
class Alert:
    """Single triggered alert event."""

    date: dt.date
    rule_id: str
    host: str
    message: str

    def format_line(self) -> str:
        return f"{self.date.isoformat()} {self.rule_id} {self.host} {self.message}"


def _parse_fraction(value: Any, field_name: str, context: str) -> Fraction:
    """Parse a finite numeric value into an exact Fraction."""
    if isinstance(value, bool):
        raise ValueError(f"{context}: {field_name} must be numeric, got boolean")
    text = str(value).strip()
    if not text:
        raise ValueError(f"{context}: {field_name} is empty")
    try:
        frac = Fraction(text)
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"{context}: invalid {field_name} value {value!r}") from exc
    return frac


def _parse_positive_int(value: Any, field_name: str, context: str) -> int:
    """Parse a positive integer (>= 1)."""
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, str) and value.strip().isdigit():
            value = int(value.strip())
        else:
            raise ValueError(f"{context}: {field_name} must be an integer, got {value!r}")
    if value < 1:
        raise ValueError(f"{context}: {field_name} must be >= 1, got {value}")
    return value


def _format_number(value: Fraction) -> str:
    """Format an exact Fraction cleanly without trailing decimal zeros."""
    if value.denominator == 1:
        return str(value.numerator)
    # Render up to 6 decimal places when non-integer, stripping trailing zeros.
    scaled = round(float(value), 6)
    text = f"{scaled:.6f}".rstrip("0").rstrip(".")
    return text


def _natural_id_key(rule_id: str) -> list[tuple[int, int | str]]:
    """Sort key so numeric rule IDs order numerically ('2' before '10')."""
    parts = [part for part in re.split(r"(\d+)", rule_id) if part]
    return [(0, int(part)) if part.isdigit() else (1, part) for part in parts]


def load_snapshots(csv_path: Path) -> dict[str, list[Snapshot]]:
    """Load CSV snapshots grouped by host and sorted chronologically."""
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError(f"CSV file is empty or missing header: {csv_path}")

        fieldnames = [name.strip() for name in reader.fieldnames]
        reader.fieldnames = fieldnames
        missing_cols = [col for col in REQUIRED_CSV_COLUMNS if col not in fieldnames]
        if missing_cols:
            raise ValueError(
                f"CSV file missing required columns: {', '.join(missing_cols)}"
            )

        by_host_date: dict[tuple[str, dt.date], Snapshot] = {}
        for line_num, raw_row in enumerate(reader, start=2):
            if raw_row is None or all(
                v is None or str(v).strip() == "" for v in raw_row.values()
            ):
                continue

            context = f"{csv_path}:{line_num}"
            date_str = (raw_row.get("date") or "").strip()
            host = (raw_row.get("host") or "").strip()
            if not date_str:
                raise ValueError(f"{context}: missing date")
            if not host:
                raise ValueError(f"{context}: missing host")
            try:
                snap_date = dt.date.fromisoformat(date_str)
            except ValueError as exc:
                raise ValueError(f"{context}: invalid ISO date {date_str!r}") from exc

            used_gb = _parse_fraction(raw_row.get("used_gb", ""), "used_gb", context)
            total_gb = _parse_fraction(raw_row.get("total_gb", ""), "total_gb", context)
            inode_pct = _parse_fraction(raw_row.get("inode_pct", ""), "inode_pct", context)

            if total_gb <= 0:
                raise ValueError(f"{context}: total_gb must be > 0, got {total_gb}")
            if used_gb < 0:
                raise ValueError(f"{context}: used_gb must be >= 0, got {used_gb}")
            if inode_pct < 0 or inode_pct > 100:
                raise ValueError(
                    f"{context}: inode_pct must be between 0 and 100, got {inode_pct}"
                )

            snapshot = Snapshot(
                date=snap_date,
                host=host,
                used_gb=used_gb,
                total_gb=total_gb,
                inode_pct=inode_pct,
            )
            key = (host, snap_date)
            existing = by_host_date.get(key)
            if existing is not None and existing != snapshot:
                raise ValueError(
                    f"{context}: conflicting duplicate snapshot for host={host!r} "
                    f"date={snap_date.isoformat()}"
                )
            by_host_date[key] = snapshot

    grouped: dict[str, list[Snapshot]] = {}
    for (_, _), snapshot in by_host_date.items():
        grouped.setdefault(snapshot.host, []).append(snapshot)
    for snapshots in grouped.values():
        snapshots.sort(key=lambda s: s.date)
    return grouped


def load_rules(rules_path: Path) -> list[dict[str, Any]]:
    """Load and validate rule definitions from JSON."""
    with rules_path.open("r", encoding="utf-8-sig") as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        raise ValueError(f"Rules file must contain a JSON array: {rules_path}")

    for idx, rule in enumerate(data):
        context = f"{rules_path} rule[{idx}]"
        if not isinstance(rule, dict):
            raise ValueError(f"{context}: rule must be a JSON object")
        for req in ("id", "host", "type"):
            if req not in rule or str(rule[req]).strip() == "":
                raise ValueError(f"{context}: missing required field {req!r}")
    return data


def _eval_utilization_pct(rule: dict[str, Any], snapshots: list[Snapshot]) -> list[Alert]:
    context = f"rule {rule['id']!r}"
    threshold_pct = _parse_fraction(rule["threshold_pct"], "threshold_pct", context)
    hysteresis_pct = _parse_fraction(
        rule.get("hysteresis_pct", 0), "hysteresis_pct", context
    )
    if hysteresis_pct < 0:
        raise ValueError(f"{context}: hysteresis_pct must be >= 0")
    reset_pct = threshold_pct - hysteresis_pct

    alerts: list[Alert] = []
    active = False
    msg = f"utilization_pct >= {_format_number(threshold_pct)}%"

    for snap in snapshots:
        util = snap.disk_util_pct
        if not active:
            if util >= threshold_pct:
                alerts.append(Alert(snap.date, str(rule["id"]), snap.host, msg))
                active = True
        elif util < reset_pct:
            active = False
    return alerts


def _eval_daily_growth_gb(rule: dict[str, Any], snapshots: list[Snapshot]) -> list[Alert]:
    context = f"rule {rule['id']!r}"
    min_delta_gb = _parse_fraction(rule["min_delta_gb"], "min_delta_gb", context)
    streak_days = _parse_positive_int(rule["streak_days"], "streak_days", context)

    alerts: list[Alert] = []
    streak = 0
    active = False
    msg = (
        f"daily_growth_gb >= {_format_number(min_delta_gb)}GB ({streak_days}d)"
    )

    for idx in range(1, len(snapshots)):
        prev_snap = snapshots[idx - 1]
        curr_snap = snapshots[idx]
        if (curr_snap.date - prev_snap.date).days != 1:
            # Missing day breaks a consecutive-day growth streak.
            streak = 0
            active = False
            continue

        delta_gb = curr_snap.used_gb - prev_snap.used_gb
        if delta_gb >= min_delta_gb:
            streak += 1
        else:
            streak = 0
            active = False

        if streak >= streak_days and not active:
            alerts.append(Alert(curr_snap.date, str(rule["id"]), curr_snap.host, msg))
            active = True

    return alerts


def _eval_days_to_full(rule: dict[str, Any], snapshots: list[Snapshot]) -> list[Alert]:
    context = f"rule {rule['id']!r}"
    lookback_days = _parse_positive_int(
        rule["lookback_days"], "lookback_days", context
    )
    max_days_left = _parse_fraction(rule["max_days_left"], "max_days_left", context)
    if max_days_left < 0:
        raise ValueError(f"{context}: max_days_left must be >= 0")

    alerts: list[Alert] = []
    active = False
    msg = f"days_to_full <= {_format_number(max_days_left)}d ({lookback_days}d)"

    for idx in range(lookback_days, len(snapshots)):
        start_snap = snapshots[idx - lookback_days]
        curr_snap = snapshots[idx]
        elapsed_days = (curr_snap.date - start_snap.date).days
        total_growth = curr_snap.used_gb - start_snap.used_gb
        avg_daily_growth = total_growth / elapsed_days

        if avg_daily_growth > 0:
            days_left = curr_snap.remaining_gb / avg_daily_growth
            condition_met = days_left <= max_days_left
        else:
            condition_met = False

        if condition_met:
            if not active:
                alerts.append(
                    Alert(curr_snap.date, str(rule["id"]), curr_snap.host, msg)
                )
                active = True
        else:
            active = False

    return alerts


def _eval_inode_divergence(
    rule: dict[str, Any], snapshots: list[Snapshot]
) -> list[Alert]:
    context = f"rule {rule['id']!r}"
    min_gap_pct = _parse_fraction(rule["min_gap_pct"], "min_gap_pct", context)

    alerts: list[Alert] = []
    msg = f"inode_divergence >= {_format_number(min_gap_pct)}%"

    if not snapshots:
        return alerts

    prev_gap = snapshots[0].inode_pct - snapshots[0].disk_util_pct
    for idx in range(1, len(snapshots)):
        curr_snap = snapshots[idx]
        curr_gap = curr_snap.inode_pct - curr_snap.disk_util_pct
        if prev_gap < min_gap_pct and curr_gap >= min_gap_pct:
            alerts.append(Alert(curr_snap.date, str(rule["id"]), curr_snap.host, msg))
        prev_gap = curr_gap

    return alerts


RULE_EVALUATORS = {
    "utilization_pct": _eval_utilization_pct,
    "daily_growth_gb": _eval_daily_growth_gb,
    "days_to_full": _eval_days_to_full,
    "inode_divergence": _eval_inode_divergence,
}


def evaluate_alerts(
    snapshots_by_host: dict[str, list[Snapshot]], rules: list[dict[str, Any]]
) -> list[Alert]:
    """Evaluate all rules against snapshots and return sorted alerts."""
    alerts: list[Alert] = []
    for rule in rules:
        rule_type = str(rule["type"]).strip()
        evaluator = RULE_EVALUATORS.get(rule_type)
        if evaluator is None:
            raise ValueError(f"rule {rule['id']!r}: unknown rule type {rule_type!r}")

        host = str(rule["host"]).strip()
        host_snapshots = snapshots_by_host.get(host, [])
        try:
            alerts.extend(evaluator(rule, host_snapshots))
        except KeyError as exc:
            raise ValueError(
                f"rule {rule['id']!r}: missing required parameter {exc}"
            ) from exc

    alerts.sort(key=lambda a: (a.date, _natural_id_key(a.rule_id), a.host))
    return alerts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate disk and inode capacity rules on daily snapshots."
    )
    parser.add_argument("disk_usage_csv", type=Path, help="Path to disk usage CSV")
    parser.add_argument("rules_json", type=Path, help="Path to rules JSON")
    args = parser.parse_args(argv)

    try:
        snapshots = load_snapshots(args.disk_usage_csv)
        rules = load_rules(args.rules_json)
        alerts = evaluate_alerts(snapshots, rules)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    for alert in alerts:
        print(alert.format_line())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
