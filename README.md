# Server Disk Capacity Monitor

Evaluates daily disk and inode usage snapshots against JSON capacity rules and prints triggered alerts ordered by date and rule ID.

## How to Run

Requires **Python 3.10+** (standard library only, nothing to install):

```bash
python alerts.py sample_disk_usage.csv sample_rules.json
```

Run the test suite:

```bash
python -m unittest discover -s tests -v
```

## Design & Edge-Case Handling

- **Exact arithmetic (`fractions.Fraction`)**: Prevents IEEE-754 float boundary errors (e.g., `580 / 1000 * 100 == 57.99999999999999 < 58`).
- **Out-of-order & messy CSVs**: Handles UTF-8 BOM, whitespace, blank lines, reordered/extra columns, and sorts snapshots chronologically per host. Identical duplicate `(host, date)` rows are deduplicated; conflicting duplicates fail loudly.
- **Missing dates**:
  - `daily_growth_gb` resets streaks on calendar gaps (`delta_days != 1`) so multi-day jumps are not miscounted as single-day growth.
  - `days_to_full` waits until `lookback_days` transitions exist and divides total growth by elapsed calendar days (`only when avg_daily_growth > 0`).
  - `inode_divergence` compares against the prior snapshot and never fires on the first snapshot.
- **Alert ordering**: Sorted by `(date, natural_rule_id, host)` so `"2"` precedes `"10"`.

## AI Assistant Usage & Review Notes

- **Prompts used (in brief)**: Provided the project specification and asked for a zero-dependency Python CLI (`alerts.py`), unit tests covering real-data edge cases, and sample inputs.
- **Assumptions & edge cases verified**: Confirmed `days_to_full` waits for `lookback_days` transitions before evaluating (and resets on recovery), `daily_growth_gb` breaks streaks on missing calendar days, `inode_divergence` compares against the prior snapshot, and `fractions.Fraction` eliminates IEEE-754 float boundary misses.
- **Manual review / changes**: *(Add any specific edits or test cases you customized before final submission.)*
