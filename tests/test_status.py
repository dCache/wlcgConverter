"""The status line: logged once an hour by the batch loop, and at any time on SIGUSR1."""

import datetime
import logging

import pytest

import wlcgConverter
from conftest import billing_record, make_config
from test_delivery import (EndOfTest, FakeConsumer, amq_config, billing_consumer, kafka_batch,
                           sender_with)
from wlcgConverter import REPORT_SECONDS, DeliveryError, Status

START = datetime.datetime(2026, 12, 7, 13, 0, 0)


class Clock:
    """A fake clock: monotonic seconds and the matching wall time."""

    def __init__(self):
        self.seconds = 0.0

    def monotonic(self):
        return self.seconds

    def now(self):
        return START + datetime.timedelta(seconds=self.seconds)


def status_with(clock, sending=True):
    return Status(sending, clock=clock.monotonic, now=clock.now)


def test_a_fresh_status_line():
    status = status_with(Clock())
    assert status.line() == ("Since 2026-12-07 13:00:00: 0 billing messages read, 0 records converted, "
                             "0 sent to the AMQ broker, 0 skipped; last batch committed: none yet. "
                             "Now: starting, since 2026-12-07 13:00:00.")


def test_committed_batches_are_added_up():
    clock = Clock()
    status = status_with(clock)
    status.committed(500, {"records": 40, "sent": 38, "skipped": 1})
    clock.seconds = 125
    status.committed(200, {"records": 10, "sent": 10, "skipped": 0})
    status.doing("waiting for billing messages")
    assert status.line() == ("Since 2026-12-07 13:00:00: 700 billing messages read, 50 records converted, "
                             "48 sent to the AMQ broker, 1 skipped; last batch committed: 2026-12-07 13:02:05. "
                             "Now: waiting for billing messages, since 2026-12-07 13:02:05.")


def test_without_send_data_the_line_says_so():
    status = status_with(Clock(), sending=False)
    status.committed(10, {"records": 3, "sent": 0, "skipped": 0})
    assert "3 records converted, none sent (send_data is off), 0 skipped" in status.line()


def test_an_activity_keeps_its_start_time():
    clock = Clock()
    status = status_with(clock)
    status.doing("waiting for billing messages")
    clock.seconds = 600
    status.doing("waiting for billing messages")
    assert status.line().endswith("Now: waiting for billing messages, since 2026-12-07 13:00:00.")
    status.doing("converting 3 billing messages")
    assert status.line().endswith("Now: converting 3 billing messages, since 2026-12-07 13:10:00.")


def test_the_line_is_logged_once_per_period_and_the_counts_restart(caplog):
    clock = Clock()
    status = status_with(clock)
    status.committed(5, {"records": 2, "sent": 2, "skipped": 0})
    with caplog.at_level(logging.INFO, logger="wlcgConverter"):
        clock.seconds = REPORT_SECONDS - 1
        status.report_if_due()
        assert caplog.text == ""
        clock.seconds = REPORT_SECONDS
        status.report_if_due()
    assert "Since 2026-12-07 13:00:00: 5 billing messages read, 2 records converted" in caplog.text
    assert status.line().startswith("Since 2026-12-07 14:00:00: 0 billing messages read")
    assert status.last_commit == START          # kept across periods


# --- counted by the batch loop -------------------------------------------------------------------

def run(consumer, converter):
    with pytest.raises(EndOfTest):
        consumer.run(converter)


def test_the_loop_counts_committed_batches():
    sender, _ = sender_with("confirm")
    converter = wlcgConverter.WlcgConverter(amq_config(), sender=sender)
    not_json = type("Message", (), {"value": None})()
    batch = kafka_batch(billing_record(), billing_record(top={"msgType": "transfer"}), billing_record())
    batch["partition-0"].append(not_json)
    run(billing_consumer(FakeConsumer([batch, {}])), converter)
    status = converter.status
    assert (status.read, status.records, status.sent, status.skipped) == (4, 2, 2, 1)
    assert status.last_commit is not None
    assert status.activity == "waiting for billing messages"


def test_the_ip_filter_counts_as_converted_but_not_sent():
    sender, _ = sender_with("confirm")
    conf = amq_config(ip_filter_is_active=True, ipv6_network_address="2001:638:700::", ipv6_cidr="48")
    converter = wlcgConverter.WlcgConverter(conf, sender=sender)
    run(billing_consumer(FakeConsumer([kafka_batch(billing_record())])), converter)
    assert (converter.status.records, converter.status.sent) == (1, 0)


def test_an_unconfirmed_batch_is_not_counted_and_shows_what_was_waited_for():
    sender, _ = sender_with("silent")
    converter = wlcgConverter.WlcgConverter(amq_config(), sender=sender)
    consumer = billing_consumer(FakeConsumer([kafka_batch(billing_record(), billing_record())]))
    with pytest.raises(DeliveryError):
        consumer.run(converter)
    assert (converter.status.read, converter.status.last_commit) == (0, None)
    assert converter.status.activity == "waiting for the AMQ broker to confirm 2 records"


def test_without_send_data_the_loop_counts_converted_records():
    converter = wlcgConverter.WlcgConverter(make_config())
    run(billing_consumer(FakeConsumer([kafka_batch(billing_record(), billing_record())])), converter)
    assert (converter.status.records, converter.status.sent) == (2, 0)
