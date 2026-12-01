"""
Reads dCache's daily billing files, written with billing.format.json=true: one JSON
record per line, the same JSON as the Kafka messages. dCache names them
billing-YYYY.MM.DD and puts them in <billing.text.dir>/YYYY/MM/, or directly in
<billing.text.dir> with billing.text.flat-dir=true.
"""

import json
import logging
import os
import re
import time
from collections import namedtuple

logger = logging.getLogger('wlcgConverter')

# Where the read positions are kept. A fixed path, no setting: it is the systemd unit's
# StateDirectory. Deliberate choice; a setting with this default can be added if a site needs it.
POSITIONS_FILE = "/var/lib/wlcg_converter/billing_positions.json"

# bytes read from one file at a time; a billing record is a few kB
READ_SIZE = 8 * 1024 * 1024

# billing-error-YYYY.MM.DD holds copies of the failed records and is not matched
FILE_NAME = re.compile(r"billing-\d{4}\.\d{2}\.\d{2}$")
YEAR, MONTH = re.compile(r"\d{4}$"), re.compile(r"\d{2}$")

# a billing message as BatchSource.run() expects it: the decoded record as .value
Line = namedtuple("Line", "value")


def decode_line(line):
    """The billing JSON of one line, or None if it is not JSON."""
    try:
        return json.loads(line.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None


class BillingFiles:
    """
    Reads new complete lines from the billing files, in file name order, and keeps a read
    position per file. Positions are saved only by commit(), after the batch was delivered,
    so after a crash the uncommitted lines are read again.
    """

    def __init__(self, billing_dir, protocol, batch_size, positions_file=POSITIONS_FILE, idle_seconds=1.0):
        self.billing_dir = billing_dir
        self.positions_file = positions_file
        self.batch_size = batch_size
        self.idle_seconds = idle_seconds
        # process() skips other protocols anyway; this skips them before json.loads
        self.marker = ('"%s"' % protocol).encode('utf-8')
        committed = self._load()
        if committed is None:
            # first start: begin at the current end of every file, nothing old is sent
            committed = {path: self._size(path) or 0 for path in self._find(None)}
            self._save(committed)
            logger.info("No %s yet: starting at the end of %d billing files.", positions_file, len(committed))
        self.committed = committed
        self.pending = dict(committed)

    def poll(self):
        """
        Up to batch_size messages from the lines added since the last poll. Waits
        idle_seconds when no file has grown, like Kafka's poll timeout.
        """
        self._add_new_files()
        batch = []
        moved = False
        for path in self._ordered(self.pending):
            size = self._size(path)
            if size is None or size <= self.pending[path]:
                continue
            offset = self._read(path, self.pending[path], size, batch)
            # a half-written last line alone does not count, or this would loop without a pause
            moved = moved or offset > self.pending[path]
            self.pending[path] = offset
            if len(batch) >= self.batch_size:
                break
        if not moved:
            time.sleep(self.idle_seconds)
        return batch

    def commit(self):
        """Save the positions of everything polled so far."""
        self._save(self.pending)
        self.committed = dict(self.pending)

    def close(self):
        """Nothing to release: files are opened only while they are read."""

    def _read(self, path, offset, size, batch):
        """Append messages of the complete lines from offset on to batch; return the new offset."""
        with open(os.path.join(self.billing_dir, path), 'rb') as f:
            while offset < size and len(batch) < self.batch_size:
                f.seek(offset)
                data = f.read(min(READ_SIZE, size - offset))
                end = data.rfind(b'\n')
                if end < 0:
                    # the last line is still being written: read it at the next poll
                    break
                for line in data[:end + 1].splitlines(keepends=True):
                    offset += len(line)
                    if self.marker in line:
                        batch.append(Line(decode_line(line)))
                        if len(batch) >= self.batch_size:
                            break
        return offset

    def _add_new_files(self):
        """Files newer (by name) than every known one are new days: read them from the start."""
        newest = max((os.path.basename(path) for path in self.pending), default="")
        for path in self._find(newest[len("billing-"):len("billing-YYYY.MM")] or None):
            if path not in self.pending and os.path.basename(path) > newest:
                logger.info("New billing file %s.", path)
                self.pending[path] = 0

    def _find(self, oldest_month):
        """
        Billing file paths relative to billing_dir: directly in it and in its YYYY/MM folders,
        from oldest_month ('YYYY.MM', or None for all) on.
        """
        found = [name for name in os.listdir(self.billing_dir) if FILE_NAME.match(name)]
        for year in os.listdir(self.billing_dir):
            year_dir = os.path.join(self.billing_dir, year)
            if not YEAR.match(year) or not os.path.isdir(year_dir):
                continue
            for month in os.listdir(year_dir):
                month_dir = os.path.join(year_dir, month)
                if not MONTH.match(month) or not os.path.isdir(month_dir):
                    continue
                if oldest_month is not None and "%s.%s" % (year, month) < oldest_month:
                    continue
                found += [os.path.join(year, month, name) for name in os.listdir(month_dir)
                          if FILE_NAME.match(name)]
        return self._ordered(found)

    @staticmethod
    def _ordered(paths):
        """By file name, which holds the full date, so months and years sort correctly."""
        return sorted(paths, key=lambda path: (os.path.basename(path), path))

    def _size(self, path):
        """Size of the file, or None if it is gone."""
        try:
            return os.stat(os.path.join(self.billing_dir, path)).st_size
        except FileNotFoundError:
            return None

    def _load(self):
        """The saved positions, or None at the first start."""
        try:
            with open(self.positions_file, 'r') as f:
                positions = json.load(f)
        except FileNotFoundError:
            return None
        except ValueError as e:
            raise ValueError("%s is damaged (%s); remove it to start at the end of the billing files"
                             % (self.positions_file, e))
        if not isinstance(positions, dict) or not all(
                isinstance(k, str) and isinstance(v, int) and v >= 0 for k, v in positions.items()):
            raise ValueError("%s is damaged; remove it to start at the end of the billing files"
                             % self.positions_file)
        return positions

    def _save(self, positions):
        """Write the positions atomically: a crash leaves either the old or the new file."""
        tmp = self.positions_file + ".tmp"
        with open(tmp, 'w') as f:
            json.dump(positions, f, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.positions_file)
        folder = os.open(os.path.dirname(os.path.abspath(self.positions_file)), os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
