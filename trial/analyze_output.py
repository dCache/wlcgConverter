#!/usr/bin/env python3
"""
Report on a wlcgConverter output file (one JSON record per line), to find gaps and bugs
after a trial run. Read-only; standard library only. Reads the file once, line by line,
so memory stays small however large the file is (about 70 MB for a million records,
mostly the durations kept for the median).

    python3 analyze_output.py trial-output.json                 # report, examples masked: safe to share
    python3 analyze_output.py trial-output.json --examples      # also show unmasked examples: keep local
"""

import argparse
import ipaddress
import json
import re
import sys
from array import array
from collections import Counter

FIELDS = [
    "start_time", "end_time", "operation", "protocol", "protocol_version",
    "server_technology", "server_site", "server_version", "storage_instance",
    "ipver", "src_hostname", "src_ip", "dst_hostname", "dst_ip",
    "vo", "activity", "auth_method",
    "file_path", "file_name", "file_size", "transferred_volume",
    "status_code", "error_message", "storage_internal_traffic",
    "src_site", "dst_site", "traffic_scope", "remote_access",
]
TYPES = {
    "start_time": int, "end_time": int, "file_size": int, "transferred_volume": int,
    "status_code": int, "storage_internal_traffic": bool, "remote_access": bool,
}
CATEGORICAL = [
    "operation", "protocol", "protocol_version", "server_technology", "server_site",
    "server_version", "storage_instance", "ipver", "vo", "activity", "auth_method",
    "traffic_scope", "remote_access", "storage_internal_traffic", "status_code",
]

# what must never be in a record, or should be looked at
PRIVACY = {
    "DN": re.compile(r"/DC=|/CN=|\bCN="),
    "email": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z0-9.-]+"),
    "user area in path": re.compile(r"/user/[^/]+|/users/[^/]+|/home/[^/]+|/user\.[^/]+"),
    "host name": re.compile(r"\b[a-z0-9-]+(\.[a-z0-9-]+)*\.(de|ch|org|net|edu|gov|com|uk|fr|it|es|nl)\b", re.I),
    "IP address": re.compile(r"\b\d{1,3}(\.\d{1,3}){3}\b|\b[0-9a-f]{1,4}(:[0-9a-f]{0,4}){3,7}\b", re.I),
}
# fields that hold IP addresses by design
EXPECTED_IP_FIELDS = {"src_ip", "dst_ip", "src_hostname", "dst_hostname", "src_site", "dst_site"}


def mask(text):
    """Keep the shape of a value, hide its content: letters -> x, digits -> 9."""
    return re.sub(r"[0-9]", "9", re.sub(r"[A-Za-z]", "x", str(text)))


def is_ip(value):
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


class Report:

    def __init__(self, show_examples):
        self.show = show_examples
        self.lines = []

    def out(self, text=""):
        self.lines.append(text)

    def example(self, value):
        return repr(value) if self.show else mask(value)


class Totals:
    """
    Everything the report needs, collected record by record, so the file is read once and
    memory does not grow with its size. Only the durations are kept (8 bytes per record)
    for the exact median.
    """

    def __init__(self):
        self.n = 0
        self.broken = 0
        self.field_sets = Counter()
        # field -> Counter of "null", "empty", "unknown", "wrong"
        self.field_problems = {field: Counter() for field in FIELDS}
        self.distributions = {field: Counter() for field in CATEGORICAL}
        self.checks = Counter()
        self.durations = array("q")
        # privacy check name -> (Counter of fields, {field: first example})
        self.privacy = {name: (Counter(), {}) for name in PRIVACY}
        self.messages = Counter()

    def add(self, rec):
        self.n += 1
        self.field_sets[tuple(rec)] += 1
        self._fields(rec)
        for field in CATEGORICAL:
            self.distributions[field][json.dumps(rec.get(field, "<absent>"))] += 1
        self._consistency(rec)
        self._privacy(rec)
        if rec.get("error_message"):
            self.messages[rec.get("error_message")] += 1

    def _fields(self, rec):
        for field in FIELDS:
            if field not in rec:
                continue
            v = rec[field]
            problems = self.field_problems[field]
            if v is None:
                problems["null"] += 1
            if v == "":
                problems["empty"] += 1
            if v == "unknown":
                problems["unknown"] += 1
            if v is not None and (type(v) is not TYPES[field] if field in TYPES else not isinstance(v, str)):
                problems["wrong"] += 1

    def _consistency(self, rec):
        checks = self.checks
        start, end = rec.get("start_time"), rec.get("end_time")
        if isinstance(start, int) and isinstance(end, int):
            if start > end:
                checks["start_time after end_time"] += 1
            self.durations.append(end - start)
            if not 1500000000000 < end < 2500000000000:
                checks["end_time outside 2017-2049"] += 1
        for field in ("file_size", "transferred_volume"):
            if isinstance(rec.get(field), int) and rec[field] < 0:
                checks["negative " + field] += 1
        size, volume = rec.get("file_size"), rec.get("transferred_volume")
        if isinstance(size, int) and isinstance(volume, int) and volume > size:
            checks["transferred_volume > file_size (%s)" % rec.get("operation")] += 1
        if rec.get("operation") == "write" and size == 0 and rec.get("status_code") == 0:
            checks["successful write with file_size 0"] += 1
        status = rec.get("status_code")
        if status == 0 and rec.get("error_message"):
            checks["status_code 0 with an error_message"] += 1
        if status not in (0, None) and not rec.get("error_message"):
            checks["failure without error_message"] += 1
        for end_name in ("src", "dst"):
            ip = rec.get(end_name + "_ip")
            if ip and not is_ip(ip):
                checks[end_name + "_ip is not an IP address"] += 1
            if ip == "":
                checks[end_name + "_ip empty"] += 1
            if rec.get(end_name + "_hostname") != ip:
                checks[end_name + "_hostname differs from " + end_name + "_ip"] += 1
        if rec.get("traffic_scope") == "LAN" and rec.get("src_site") != rec.get("dst_site"):
            checks["LAN with different src_site and dst_site"] += 1
        if rec.get("traffic_scope") == "UNKNOWN" and "remote_access" in rec:
            checks["UNKNOWN with remote_access set"] += 1
        if rec.get("file_name") == rec.get("file_path"):
            checks["file_name equals file_path (no prefix stripped)"] += 1
        if rec.get("vo") == "unknown" and rec.get("auth_method") == "token":
            checks["token login without vo"] += 1

    def _privacy(self, rec):
        for name, pattern in PRIVACY.items():
            hits, examples = self.privacy[name]
            for field, value in rec.items():
                if not isinstance(value, str) or (name == "IP address" and field in EXPECTED_IP_FIELDS):
                    continue
                match = pattern.search(value)
                if match:
                    hits[field] += 1
                    examples.setdefault(field, match.group(0))


def analyze(path, show_examples):
    r = Report(show_examples)
    t = Totals()
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                t.broken += 1
                continue
            if isinstance(record, dict):
                t.add(record)
            else:
                t.broken += 1

    n = t.n
    r.out("# Trial run report: %s" % path)
    r.out("")
    r.out("records: %d   lines that are not a JSON object: %d" % (n, t.broken))
    if not n:
        return r

    # --- fields and types ---
    r.out("")
    r.out("## Fields and types")
    for keys, count in t.field_sets.most_common():
        missing = [k for k in FIELDS if k not in keys]
        extra = [k for k in keys if k not in FIELDS]
        r.out("- %d records: %d fields; missing %s; extra %s" % (count, len(keys), missing or "-", extra or "-"))
    for field in FIELDS:
        p = t.field_problems[field]
        if p["null"] or p["empty"] or p["unknown"] or p["wrong"]:
            r.out("- %-24s null %6d   empty %6d   unknown %6d   wrong type %6d"
                  % (field, p["null"], p["empty"], p["unknown"], p["wrong"]))

    # --- value distributions ---
    r.out("")
    r.out("## Value distributions (top 10)")
    for field in CATEGORICAL:
        counts = t.distributions[field]
        top = ", ".join("%s: %d" % (value, count) for value, count in counts.most_common(10))
        r.out("- %s (%d distinct): %s" % (field, len(counts), top))

    # --- consistency ---
    r.out("")
    r.out("## Consistency checks")
    for name, count in sorted(t.checks.items()):
        r.out("- %-52s %6d  (%.1f%%)" % (name, count, 100.0 * count / n))
    if not t.checks:
        r.out("- no problems found")
    if t.durations:
        durations = sorted(t.durations)
        r.out("- duration ms: min %d, median %d, max %d"
              % (durations[0], durations[len(durations) // 2], durations[-1]))

    # --- privacy ---
    r.out("")
    r.out("## Privacy scan")
    r.out("Examples are %s." % ("shown unmasked: keep this report local" if show_examples
                                else "masked (letters -> x, digits -> 9); rerun with --examples locally to see them"))
    for name in PRIVACY:
        hits, examples = t.privacy[name]
        if hits:
            for field, count in hits.most_common():
                r.out("- %-18s in %-15s %6d records, e.g. %s" % (name, field, count, r.example(examples[field])))
        else:
            r.out("- %-18s none" % name)

    # --- error messages ---
    r.out("")
    r.out("## Error messages (top 15)")
    messages = t.messages
    if messages:
        longest = max(len(m) for m in messages)
        r.out("- %d records with a message, %d distinct, longest %d characters"
              % (sum(messages.values()), len(messages), longest))
        for message, count in messages.most_common(15):
            r.out("  - %6d  %s" % (count, r.example(message[:120])))
    else:
        r.out("- none")
    return r


def main():
    parser = argparse.ArgumentParser(description="Report on a wlcgConverter output file.")
    parser.add_argument("output_file")
    parser.add_argument("--examples", action="store_true", help="show unmasked examples (keep the report local)")
    args = parser.parse_args()
    print("\n".join(analyze(args.output_file, args.examples).lines))


if __name__ == "__main__":
    sys.exit(main())
