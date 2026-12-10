#!/usr/bin/env python3
"""
Compare the output of two converters that read the same transfers, e.g. a Kafka trial and a
file input trial on the same node. Read-only; standard library only. Files ending in .gz are
read compressed.

Only full hours that both outputs cover are compared, by the records' end_time (UTC). Each
record is compared whole: two records match only if every field is equal. For records without
a match, the fields that differ are listed by name, from a record with the same file_path and
end_time on the other side.

    python3 compare_outputs.py --kafka trial-output.json-20261215 --files file-output.json-20261215
    python3 compare_outputs.py --kafka a.json b.json.gz --files c.json d.json.gz --examples   # keep local

Without --examples the report holds counts and field names only, so it can be shared.
"""

import argparse
import datetime
import gzip
import hashlib
import json
from collections import Counter, defaultdict

HOUR_MS = 3600 * 1000


def records(paths):
    """Each record of the files, in order; a line that is not a JSON record is counted and skipped."""
    for path in paths:
        opener = gzip.open if path.endswith(".gz") else open
        with opener(path, "rt", encoding="utf-8") as f:
            for line in f:
                try:
                    record = json.loads(line)
                except ValueError:
                    record = None
                if isinstance(record, dict) and isinstance(record.get("end_time"), int):
                    yield record
                else:
                    yield None


def digest(record):
    return hashlib.blake2b(json.dumps(record, sort_keys=True).encode(), digest_size=16).digest()


def read_side(paths):
    """Per hour, a Counter of record digests; also the range of end_time and the unreadable lines."""
    hours = defaultdict(Counter)
    first = last = None
    unreadable = 0
    for record in records(paths):
        if record is None:
            unreadable += 1
            continue
        end = record["end_time"]
        hours[end // HOUR_MS][digest(record)] += 1
        first = end if first is None else min(first, end)
        last = end if last is None else max(last, end)
    return hours, first, last, unreadable


def hour_name(hour):
    return datetime.datetime.fromtimestamp(hour * 3600, datetime.timezone.utc).strftime("%Y-%m-%d %H:00")


def unmatched(paths, wanted):
    """The records whose digests are in wanted (digest -> how many), read again from the files."""
    left = Counter(wanted)
    found = []
    for record in records(paths):
        if record is None:
            continue
        key = digest(record)
        if left[key] > 0:
            left[key] -= 1
            found.append(record)
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--kafka", nargs="+", required=True, help="output files of the Kafka converter")
    parser.add_argument("--files", nargs="+", required=True, help="output files of the file input converter")
    parser.add_argument("--examples", action="store_true", help="print up to 3 unmatched records per side")
    args = parser.parse_args()

    sides = {"kafka": read_side(args.kafka), "files": read_side(args.files)}
    for name, (_, first, _, unreadable) in sides.items():
        if first is None:
            raise SystemExit("No records in the %s output." % name)
        if unreadable:
            print("%s: %d lines that are not a record were skipped." % (name, unreadable))

    # full hours only: the first and last hour of either side may be cut by its start or end
    start = max(side[1] for side in sides.values()) // HOUR_MS + 1
    end = min(side[2] for side in sides.values()) // HOUR_MS
    if start >= end:
        raise SystemExit("The outputs share no full hour of end_time.")

    print("# Kafka vs. files, %s to %s UTC (end_time)\n" % (hour_name(start), hour_name(end)))
    print("| Hour (UTC) | Kafka | Files | Matched | Only in Kafka | Only in files |")
    print("|---|---:|---:|---:|---:|---:|")
    totals = Counter()
    only = {"kafka": Counter(), "files": Counter()}
    for hour in range(start, end):
        kafka, files = sides["kafka"][0][hour], sides["files"][0][hour]
        matched = sum((kafka & files).values())
        only_kafka, only_files = kafka - files, files - kafka
        only["kafka"].update(only_kafka)
        only["files"].update(only_files)
        row = Counter(kafka=sum(kafka.values()), files=sum(files.values()), matched=matched,
                      only_kafka=sum(only_kafka.values()), only_files=sum(only_files.values()))
        totals.update(row)
        print("| %s | %d | %d | %d | %d | %d |" % (hour_name(hour), row["kafka"], row["files"], row["matched"],
                                                   row["only_kafka"], row["only_files"]))
    columns = ("kafka", "files", "matched", "only_kafka", "only_files")
    print("| **total** | %d | %d | %d | %d | %d |\n" % tuple(totals[c] for c in columns))

    for name, paths in (("kafka", args.kafka), ("files", args.files)):
        repeated = sum(n - 1 for hour in range(start, end) for n in sides[name][0][hour].values() if n > 1)
        print("Records that %s has more than once: %d" % (name, repeated))
    print()

    if not (only["kafka"] or only["files"]):
        print("Every record matches.")
        return

    # why they differ: compare with a record of the same file_path and end_time on the other side
    extra = {name: unmatched(paths, only[name]) for name, paths in (("kafka", args.kafka), ("files", args.files))}
    by_key = {name: {(r.get("file_path"), r["end_time"]): r for r in found} for name, found in extra.items()}
    differing, alone = Counter(), Counter()
    for record in extra["kafka"]:
        other = by_key["files"].get((record.get("file_path"), record["end_time"]))
        if other is None:
            alone["kafka"] += 1
        else:
            differing.update(k for k in set(record) | set(other) if record.get(k) != other.get(k))
    alone["files"] = sum(1 for r in extra["files"] if (r.get("file_path"), r["end_time"]) not in by_key["kafka"])
    print("Unmatched records with no record of the same file_path and end_time on the other side: "
          "Kafka %d, files %d" % (alone["kafka"], alone["files"]))
    if differing:
        print("Fields that differ between records of the same file_path and end_time:")
        for field, count in differing.most_common():
            print("- %s: %d" % (field, count))

    if args.examples:
        for name, found in extra.items():
            print("\nOnly in %s (up to 3):" % name)
            for record in found[:3]:
                print(json.dumps(record, sort_keys=True))


if __name__ == "__main__":
    main()
