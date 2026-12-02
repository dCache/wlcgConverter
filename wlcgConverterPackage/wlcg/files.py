"""
Reads dCache's daily billing files, written with billing.format.json=true: one JSON
record per line, the same JSON as the Kafka messages. dCache names them
billing-YYYY.MM.DD and puts them in <billing.text.dir>/YYYY/MM/, or directly in
<billing.text.dir> with billing.text.flat-dir=true.
"""

import datetime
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

# A fully read file is dropped from the positions once it is this many days older (by name)
# than the newest file; until then late lines in it are still read (billing.text.flat-dir
# puts delayed records into older days' files). Deliberate choice; can be raised if needed.
KEEP_DAYS = 3

# bytes read from one file at a time; a billing record is a few kB
READ_SIZE = 8 * 1024 * 1024

# billing-error-YYYY.MM.DD holds copies of the failed records and is not matched
FILE_NAME = re.compile(r"billing-\d{4}\.\d{2}\.\d{2}$")
YEAR, MONTH = re.compile(r"\d{4}$"), re.compile(r"\d{2}$")

TEXT_FORMAT = "%s is in dCache's text format, not JSON: set billing.format.json=true in dCache"

# a billing message as BatchSource.run() expects it: the decoded record as .value
Line = namedtuple("Line", "value")


class BillingFormatError(Exception):
    """The billing files are not dCache's JSON billing lines; a restart cannot fix it."""


class BillingFileError(Exception):
    """Reading a billing file or saving the positions failed (an OSError); a restart may fix it."""


def file_date(path):
    """The day in a billing file's name."""
    return datetime.datetime.strptime(os.path.basename(path), "billing-%Y.%m.%d").date()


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

    def __init__(self, billing_dir, protocol, batch_size, positions_file=None, idle_seconds=1.0):
        self.billing_dir = billing_dir
        self.positions_file = positions_file or POSITIONS_FILE
        self.batch_size = batch_size
        self.idle_seconds = idle_seconds
        # process() skips other protocols anyway; this skips them before json.loads
        self.marker = ('"%s"' % protocol).encode('utf-8')
        committed = self._load()
        if committed is None:
            committed = self._first_start()
        else:
            self._report_catch_up(committed)
        self.committed = committed
        self.pending = dict(committed)
        # last seen size per file, to tell whether a vanished file still had unread lines
        self.sizes = {}
        self._check_json()

    def poll(self):
        """
        Up to batch_size messages from the lines added since the last poll. Waits
        idle_seconds when no file has grown, like Kafka's poll timeout.
        """
        try:
            return self._poll()
        except OSError as e:
            raise BillingFileError("reading the billing files: %s" % e) from e

    def commit(self):
        """Save the positions of everything polled so far, without the files no longer needed."""
        try:
            self._prune()
            self._save(self.pending)
        except OSError as e:
            raise BillingFileError("saving the read positions: %s" % e) from e
        self.committed = dict(self.pending)

    def _poll(self):
        self._add_new_files()
        batch = []
        moved = False
        for path in self._ordered(self.pending):
            size = self._size(path)
            if size is None:
                self._forget(path)
                continue
            self.sizes[path] = size
            if size < self.pending[path]:
                logger.warning("Billing file %s is smaller than its read position (%d < %d bytes): "
                               "reading it again from the start.", path, size, self.pending[path])
                self.pending[path] = 0
            if size == self.pending[path]:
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
                    if len(data) == READ_SIZE:
                        raise BillingFormatError("%s: no line end in %d bytes from offset %d; not a dCache "
                                                 "JSON billing file" % (path, READ_SIZE, offset))
                    # the last line is still being written: read it at the next poll
                    break
                for line in data[:end + 1].splitlines(keepends=True):
                    if line.startswith(b'## '):
                        raise BillingFormatError(TEXT_FORMAT % path)
                    offset += len(line)
                    if self.marker in line:
                        batch.append(Line(decode_line(line)))
                        if len(batch) >= self.batch_size:
                            break
        return offset

    def _first_start(self):
        """
        Begin at the current end of the newest files, so nothing old is sent. Only the files
        within KEEP_DAYS of the newest are recorded: older ones are never read again anyway.
        """
        found = self._find(None)
        if not found:
            logger.warning("No billing files named billing-YYYY.MM.DD in %s or its YYYY/MM folders: "
                           "waiting for dCache to write one.", self.billing_dir)
        else:
            newest = file_date(found[-1])
            found = [path for path in found if (newest - file_date(path)).days < KEEP_DAYS]
        committed = {path: self._size(path) or 0 for path in found}
        self._save(committed)
        logger.info("No %s yet: starting at the end of the billing files (%d recorded).",
                    self.positions_file, len(committed))
        return committed

    def _report_catch_up(self, committed):
        """Warn when the saved positions are days behind: every file since then is read and sent."""
        if not committed:
            return
        known = max(file_date(path) for path in committed)
        found = self._find(known.strftime("%Y.%m"))
        if not found:
            return
        days = (file_date(found[-1]) - known).days
        # one day behind is a stop across midnight
        if days > 1:
            logger.warning("The read positions end at %s, %d days before the newest billing file: all records "
                           "since then are read and sent. To start at the end of the files instead, stop the "
                           "converter and delete %s.", known.isoformat(), days, self.positions_file)

    def _forget(self, path):
        """A file in the positions is gone (removed or compressed by the site)."""
        unread = self.sizes.get(path, 0) - self.pending[path]
        if unread > 0:
            logger.warning("Billing file %s is gone with %d unread bytes: those records are not sent.",
                           path, unread)
        else:
            logger.info("Billing file %s is gone.", path)
        del self.pending[path]
        self.sizes.pop(path, None)

    def _prune(self):
        """Drop fully read files that are KEEP_DAYS older than the newest file."""
        if not self.pending:
            return
        newest = max(file_date(path) for path in self.pending)
        for path in list(self.pending):
            done = self.sizes.get(path) == self.pending[path]
            if done and (newest - file_date(path)).days >= KEEP_DAYS:
                del self.pending[path]
                self.sizes.pop(path, None)

    def _check_json(self):
        """Stop at once if the newest file is in dCache's text format, which starts with '## ' lines."""
        if not self.pending:
            return
        path = self._ordered(self.pending)[-1]
        try:
            with open(os.path.join(self.billing_dir, path), 'rb') as f:
                start = f.read(3)
        except FileNotFoundError:
            return
        if start == b'## ':
            raise BillingFormatError(TEXT_FORMAT % path)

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
