"""Drive overlap investigation, 2026-12-26. Summarize a review's timestamp,
exit and sanitized receipt files for one day. Exclude titles, links and IDs.
No provider calls or queue operations. Output is aggregate JSON on stdout.
"""

import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
from statistics import median


def stamp(path):
    return datetime.fromisoformat(path.read_text().strip().replace("Z", "+00:00"))


def summarize(base, day, operation):
    durations = []
    exits = Counter()
    pending = 0
    incomplete = 0
    long = []
    for start in base.glob("*-" + day + "/*/" + operation + "-start.utc"):
        end = start.with_name(operation + "-end.utc")
        code = start.with_name(operation + ".exit")
        if not (end.exists() and code.exists()):
            incomplete += 1
            continue
        d = (stamp(end) - stamp(start)).total_seconds()
        if d < 0:
            raise ValueError("Invalid event order")
        rc = int(code.read_text().strip())
        exits[rc] += 1
        durations.append(d)
        if d >= 300 and rc:
            long.append(d)
        if operation == "ingest" and rc == 2:
            data = json.loads(start.with_name("ingest.json").read_bytes())
            pending += int(
                data["status"] == "pending" and data["reason"] == "publication-failed"
            )
    return {
        "completed": len(durations),
        "incomplete": incomplete,
        "exit_counts": dict(exits),
        "failed_at_or_over_300s": len(long),
        "long_failure_median_s": median(long) if long else None,
        "pending_publication": pending,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, type=Path)
    parser.add_argument("--day", required=True)
    args = parser.parse_args()
    datetime.strptime(args.day, "%Y%m%d")
    print(
        json.dumps(
            {name: summarize(args.base, args.day, name) for name in ("get", "ingest")},
            sort_keys=True,
        )
    )
