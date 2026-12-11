"""Turn a Locust stats CSV into the markdown table the README carries.

    python loadtest/summarize.py loadtest/results/<stamp>_stats.csv

Prints rather than editing the README: a number goes into the README only
after someone has looked at the run that produced it.
"""

import csv
import sys

ROWS = ("runWorkflow", "run end-to-end", "poll run")


def ms(value: str) -> str:
    if not value or value == "N/A":
        return "-"
    return f"{float(value):,.0f} ms"


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    path = sys.argv[1]
    meta = sys.argv[2] if len(sys.argv) > 2 else ""

    by_name = {}
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            by_name[row["Name"]] = row

    if meta:
        print(meta)
        print()
    print("| measured | requests | failures | p50 | p95 | p99 | throughput |")
    print("|---|---:|---:|---:|---:|---:|---:|")
    for name in ROWS:
        row = by_name.get(name)
        if row is None:
            continue
        per_minute = float(row["Requests/s"]) * 60
        print(
            f"| {name} | {int(row['Request Count']):,} | {int(row['Failure Count']):,} "
            f"| {ms(row['50%'])} | {ms(row['95%'])} | {ms(row['99%'])} "
            f"| {per_minute:,.0f}/min |"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
