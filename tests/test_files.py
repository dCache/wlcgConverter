import json
import logging
import os

import pytest

from wlcg import files
from wlcg.files import BillingFiles


def line(n, protocol="Xrootd"):
    """One billing line as dCache writes it with billing.format.json=true."""
    record = {"msgType": "request", "id": n, "moverInfo": {"protocolInfo": {"protocol": protocol}}}
    return (json.dumps(record) + "\n").encode()


def append(billing_dir, path, *lines):
    full = os.path.join(billing_dir, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "ab") as f:
        f.write(b"".join(lines))


def ids(batch):
    return [message.value["id"] for message in batch]


@pytest.fixture
def billing_dir(tmp_path):
    path = tmp_path / "billing"
    path.mkdir()
    return str(path)


@pytest.fixture
def positions(tmp_path):
    return str(tmp_path / "state" / "billing_positions.json")


@pytest.fixture(autouse=True)
def state_dir(tmp_path):
    (tmp_path / "state").mkdir()


def source(billing_dir, positions, batch_size=500):
    return BillingFiles(billing_dir, "Xrootd", batch_size, positions_file=positions, idle_seconds=0)


def saved(positions):
    with open(positions) as f:
        return json.load(f)


DAY1 = "2026/11/billing-2026.11.30"
DAY2 = "2026/12/billing-2026.12.01"
DAY3 = "2026/12/billing-2026.12.02"


def test_first_start_begins_at_the_end_and_saves_it(billing_dir, positions):
    append(billing_dir, DAY1, line(1), line(2))
    src = source(billing_dir, positions)
    assert src.poll() == []
    assert saved(positions) == {DAY1: len(line(1) + line(2))}


def test_first_start_on_an_empty_directory(billing_dir, positions):
    src = source(billing_dir, positions)
    assert saved(positions) == {}
    append(billing_dir, DAY1, line(1))
    assert ids(src.poll()) == [1]


def test_new_lines_are_read_and_other_protocols_skipped(billing_dir, positions):
    append(billing_dir, DAY1, line(1))
    src = source(billing_dir, positions)
    append(billing_dir, DAY1, line(2), line(3, "Https"), line(4))
    assert ids(src.poll()) == [2, 4]
    assert src.poll() == []


def test_positions_are_saved_only_by_commit(billing_dir, positions):
    append(billing_dir, DAY1, line(1))
    src = source(billing_dir, positions)
    append(billing_dir, DAY1, line(2))
    src.poll()
    assert saved(positions) == {DAY1: len(line(1))}
    src.commit()
    assert saved(positions) == {DAY1: len(line(1) + line(2))}


def test_uncommitted_lines_are_read_again_after_a_restart(billing_dir, positions):
    append(billing_dir, DAY1, line(1))
    source(billing_dir, positions)
    append(billing_dir, DAY1, line(2), line(3))
    assert ids(source(billing_dir, positions).poll()) == [2, 3]     # polled, never committed
    src = source(billing_dir, positions)
    assert ids(src.poll()) == [2, 3]
    src.commit()
    assert source(billing_dir, positions).poll() == []


def test_a_half_written_line_waits_for_its_end(billing_dir, positions):
    append(billing_dir, DAY1, line(1))
    src = source(billing_dir, positions)
    whole = line(2)
    append(billing_dir, DAY1, whole[:10])
    assert src.poll() == []
    append(billing_dir, DAY1, whole[10:])
    assert ids(src.poll()) == [2]


def test_a_half_written_line_does_not_skip_the_pause(billing_dir, positions, monkeypatch):
    append(billing_dir, DAY1, line(1))
    src = source(billing_dir, positions)
    append(billing_dir, DAY1, line(2)[:10])
    sleeps = []
    monkeypatch.setattr(files.time, "sleep", sleeps.append)
    src.poll()
    assert sleeps == [0]


def test_batches_are_limited(billing_dir, positions):
    append(billing_dir, DAY1, line(0))
    src = source(billing_dir, positions, batch_size=2)
    append(billing_dir, DAY1, line(1), line(2), line(3))
    assert ids(src.poll()) == [1, 2]
    src.commit()
    assert saved(positions)[DAY1] == len(line(0) + line(1) + line(2))
    assert ids(src.poll()) == [3]


def test_reading_in_pieces(billing_dir, positions, monkeypatch):
    monkeypatch.setattr(files, "READ_SIZE", len(line(1)) + 5)
    append(billing_dir, DAY1, line(0))
    src = source(billing_dir, positions)
    append(billing_dir, DAY1, line(1), line(2), line(3))
    assert ids(src.poll()) == [1, 2, 3]


def test_a_line_that_is_not_json_gives_none(billing_dir, positions):
    append(billing_dir, DAY1, line(0))
    src = source(billing_dir, positions)
    append(billing_dir, DAY1, b'{"protocol": "Xrootd", broken\n')
    assert [message.value for message in src.poll()] == [None]


def test_next_day_in_a_new_month_folder(billing_dir, positions):
    append(billing_dir, DAY1, line(1))
    src = source(billing_dir, positions)
    append(billing_dir, DAY1, line(2))
    append(billing_dir, DAY2, line(3))
    assert ids(src.poll()) == [2, 3]
    src.commit()
    assert saved(positions) == {DAY1: len(line(1) + line(2)), DAY2: len(line(3))}


def test_next_day_in_a_new_year(billing_dir, positions):
    append(billing_dir, "2026/12/billing-2026.12.31", line(1))
    src = source(billing_dir, positions)
    append(billing_dir, "2027/01/billing-2027.01.01", line(2))
    assert ids(src.poll()) == [2]


def test_a_late_line_in_yesterdays_file(billing_dir, positions):
    append(billing_dir, DAY1, line(1))
    src = source(billing_dir, positions)
    append(billing_dir, DAY2, line(2))
    assert ids(src.poll()) == [2]
    append(billing_dir, DAY1, line(3))
    assert ids(src.poll()) == [3]


def test_an_outage_across_a_month_change(billing_dir, positions):
    append(billing_dir, DAY1, line(1))
    source(billing_dir, positions)
    # the converter is down while three days are written
    append(billing_dir, DAY1, line(2))
    append(billing_dir, DAY2, line(3))
    append(billing_dir, DAY3, line(4))
    assert ids(source(billing_dir, positions).poll()) == [2, 3, 4]


def test_flat_directory(billing_dir, positions):
    append(billing_dir, "billing-2026.11.30", line(1))
    src = source(billing_dir, positions)
    append(billing_dir, "billing-2026.11.30", line(2))
    append(billing_dir, "billing-2026.12.01", line(3))
    assert ids(src.poll()) == [2, 3]


def test_error_files_and_other_names_are_ignored(billing_dir, positions):
    append(billing_dir, DAY1, line(1))
    src = source(billing_dir, positions)
    append(billing_dir, "2026/12/billing-error-2026.12.01", line(2))
    append(billing_dir, "2026/12/billing-2026.12.01.gz", line(3))
    append(billing_dir, "2026/12/poolFlow-2026.12.01", line(4))
    assert src.poll() == []


def test_an_older_file_that_was_never_known_is_ignored(billing_dir, positions):
    append(billing_dir, DAY2, line(1))
    src = source(billing_dir, positions)
    append(billing_dir, DAY1, line(2))
    assert src.poll() == []


@pytest.mark.parametrize("content", ["not json", "[1, 2]", '{"x": -1}', '{"x": "1"}'])
def test_a_damaged_positions_file_stops(billing_dir, positions, content):
    with open(positions, "w") as f:
        f.write(content)
    with pytest.raises(ValueError, match="remove it to start at the end"):
        source(billing_dir, positions)


def test_no_temporary_file_is_left(billing_dir, positions):
    append(billing_dir, DAY1, line(1))
    src = source(billing_dir, positions)
    src.commit()
    assert os.listdir(os.path.dirname(positions)) == ["billing_positions.json"]


def test_a_file_that_got_smaller_is_read_again(billing_dir, positions, caplog):
    append(billing_dir, DAY1, line(1), line(2))
    src = source(billing_dir, positions)
    with open(os.path.join(billing_dir, DAY1), "wb") as f:
        f.write(line(3))
    assert ids(src.poll()) == [3]
    assert "smaller than its read position" in caplog.text


def test_a_vanished_file_with_unread_lines_is_reported(billing_dir, positions, caplog):
    append(billing_dir, DAY1, line(0))
    src = source(billing_dir, positions, batch_size=1)
    append(billing_dir, DAY1, line(1), line(2))
    assert ids(src.poll()) == [1]
    os.remove(os.path.join(billing_dir, DAY1))
    assert src.poll() == []
    assert "gone with %d unread bytes" % len(line(2)) in caplog.text
    src.commit()
    assert saved(positions) == {}


def test_a_vanished_file_that_was_read_completely(billing_dir, positions, caplog):
    caplog.set_level(logging.INFO, logger="wlcgConverter")
    append(billing_dir, DAY1, line(1))
    append(billing_dir, DAY2, line(2))
    src = source(billing_dir, positions)
    src.poll()
    os.remove(os.path.join(billing_dir, DAY1))
    src.poll()
    assert "Billing file %s is gone." % DAY1 in caplog.text
    assert "unread" not in caplog.text


def test_text_format_stops_at_the_first_start(billing_dir, positions):
    append(billing_dir, DAY1, b"## door-request-info-message $date$ ...\n", b"30.11 12:00:00 [door:...]\n")
    with pytest.raises(files.BillingFormatError, match="billing.format.json=true"):
        source(billing_dir, positions)


def test_text_format_in_a_new_file_stops(billing_dir, positions):
    append(billing_dir, DAY1, line(1))
    src = source(billing_dir, positions)
    append(billing_dir, DAY2, b"## mover-info-message $date$ ...\n")
    with pytest.raises(files.BillingFormatError, match="text format"):
        src.poll()


def test_a_huge_line_without_end_stops(billing_dir, positions, monkeypatch):
    monkeypatch.setattr(files, "READ_SIZE", 20)
    append(billing_dir, DAY1, line(1))
    src = source(billing_dir, positions)
    append(billing_dir, DAY1, b"x" * 30)
    with pytest.raises(files.BillingFormatError, match="no line end in 20 bytes"):
        src.poll()


def test_fully_read_files_are_dropped_after_keep_days(billing_dir, positions):
    append(billing_dir, "2026/11/billing-2026.11.27", line(1))
    append(billing_dir, "2026/11/billing-2026.11.28", line(2))
    append(billing_dir, DAY1, line(3))
    src = source(billing_dir, positions)
    append(billing_dir, DAY2, line(4))
    src.poll()
    src.commit()
    # 2026.12.01 is the newest: 11.28 is 3 days older and dropped, 11.30 is kept
    assert sorted(saved(positions)) == ["2026/11/billing-2026.11.30", DAY2]


def test_a_file_with_unread_lines_is_kept_however_old(billing_dir, positions):
    append(billing_dir, "2026/11/billing-2026.11.20", line(0))
    src = source(billing_dir, positions, batch_size=1)
    append(billing_dir, "2026/11/billing-2026.11.20", line(1), line(2))
    append(billing_dir, DAY2, line(3))
    assert ids(src.poll()) == [1]
    src.commit()
    assert "2026/11/billing-2026.11.20" in saved(positions)
    assert ids(src.poll()) == [2]


# --- main() with input: file -----------------------------------------------------------------------

def run_main(monkeypatch, tmp_path, billing_dir, positions, poll=None):
    """main() with input: file and a local dump; the first poll also asks the loop to stop."""
    import sys

    import yaml

    import wlcgConverter

    monkeypatch.setattr(files, "POSITIONS_FILE", positions)
    monkeypatch.setattr(wlcgConverter, "load_registry", lambda url, cache_file: None)
    real_poll = poll or wlcgConverter.BillingFileSource.poll

    def poll_once(self):
        self.stopping = True
        return real_poll(self)

    monkeypatch.setattr(wlcgConverter.BillingFileSource, "poll", poll_once)
    dump = tmp_path / "dump.json"
    raw = {"input": "file", "billing_dir": billing_dir, "instance": "cms",
           "server_site": "DESY-HH", "server_version": "10.2.5",
           "local_dump": True, "path_to_converted_json_file": str(dump),
           "config::logging": {"version": 1, "disable_existing_loggers": False}}
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(raw))
    monkeypatch.setattr(sys, "argv", ["wlcgConverter", str(config)])
    wlcgConverter.main()
    return dump


def test_main_reads_billing_files_and_saves_the_position(monkeypatch, tmp_path, billing_dir, positions):
    from conftest import billing_record
    data = (json.dumps(billing_record()) + "\n").encode()
    append(billing_dir, DAY1, data, line(2, "Https"))
    with open(positions, "w") as f:
        json.dump({DAY1: 0}, f)
    dump = run_main(monkeypatch, tmp_path, billing_dir, positions)
    assert len(dump.read_text().splitlines()) == 1
    assert saved(positions) == {DAY1: len(data + line(2, "Https"))}


def test_main_exits_2_on_text_format(monkeypatch, tmp_path, billing_dir, positions, caplog):
    append(billing_dir, DAY1, b"## door-request-info-message $date$\n")
    with caplog.at_level(logging.ERROR, logger="wlcgConverter"), pytest.raises(SystemExit) as exit_info:
        run_main(monkeypatch, tmp_path, billing_dir, positions)
    assert exit_info.value.code == 2
    assert "set billing.format.json=true" in caplog.text


def test_main_exits_2_on_damaged_positions(monkeypatch, tmp_path, billing_dir, positions, caplog):
    with open(positions, "w") as f:
        f.write("{")
    with caplog.at_level(logging.ERROR, logger="wlcgConverter"), pytest.raises(SystemExit) as exit_info:
        run_main(monkeypatch, tmp_path, billing_dir, positions)
    assert exit_info.value.code == 2
    assert "remove it to start at the end" in caplog.text


def test_main_logs_a_read_error_in_one_line(monkeypatch, tmp_path, billing_dir, positions, caplog):
    def broken(self):
        raise files.BillingFileError("reading the billing files: [Errno 5] Input/output error")

    with caplog.at_level(logging.ERROR, logger="wlcgConverter"), pytest.raises(SystemExit) as exit_info:
        run_main(monkeypatch, tmp_path, billing_dir, positions, poll=broken)
    assert exit_info.value.code == 1
    assert caplog.messages == ["Stopped: reading the billing files: [Errno 5] Input/output error; "
                               "no batch was in progress."]
    assert caplog.records[0].exc_info is None


def test_a_read_error_becomes_billing_file_error(billing_dir, positions, monkeypatch):
    append(billing_dir, DAY1, line(1))
    src = source(billing_dir, positions)
    append(billing_dir, DAY1, line(2))

    def denied(*args, **kwargs):
        raise PermissionError("denied")

    # files.open shadows the built-in open inside wlcg/files.py only
    monkeypatch.setattr(files, "open", denied, raising=False)
    with pytest.raises(files.BillingFileError, match="reading the billing files: denied"):
        src.poll()


def test_a_failed_save_becomes_billing_file_error(billing_dir, positions):
    src = source(billing_dir, positions)
    # the folder of the positions disappears
    os.remove(positions)
    os.rmdir(os.path.dirname(positions))
    with pytest.raises(files.BillingFileError, match="saving the read positions"):
        src.commit()


# --- first start and catching up -----------------------------------------------------------------

def test_the_first_start_records_only_the_newest_days(billing_dir, positions):
    for day in ("2024/03/billing-2024.03.01", "2026/11/billing-2026.11.27", "2026/11/billing-2026.11.28", DAY1):
        append(billing_dir, day, line(1))
    source(billing_dir, positions)
    assert sorted(saved(positions)) == ["2026/11/billing-2026.11.28", DAY1]


def test_the_first_start_warns_when_no_billing_file_is_found(billing_dir, positions, caplog):
    append(billing_dir, "billing-2026-11-22.json", line(1))
    source(billing_dir, positions)
    assert "No billing files named billing-YYYY.MM.DD in %s" % billing_dir in caplog.text


def test_catching_up_several_days_is_reported(billing_dir, positions, caplog):
    append(billing_dir, DAY1, line(1))
    source(billing_dir, positions)
    append(billing_dir, "2026/12/billing-2026.12.05", line(2))
    src = source(billing_dir, positions)
    assert "end at 2026-11-30, 5 days before the newest billing file" in caplog.text
    assert "delete %s" % positions in caplog.text
    assert ids(src.poll()) == [2]


def test_a_stop_across_midnight_is_not_reported(billing_dir, positions, caplog):
    append(billing_dir, DAY1, line(1))
    source(billing_dir, positions)
    append(billing_dir, DAY2, line(2))
    source(billing_dir, positions)
    assert "days before" not in caplog.text
