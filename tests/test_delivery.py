"""Delivery: records are committed in Kafka only after the broker confirms them."""

import json
import logging
import signal
import sys
from collections import namedtuple

import pytest
import yaml
from kafka.errors import KafkaTimeoutError
from kafka.serializer import Deserializer
from kafka.structs import TopicPartition

import wlcgConverter
from conftest import billing_record, make_config
from wlcgConverter import AmqSender, DeliveryError

Message = namedtuple("Message", "value")
Frame = namedtuple("Frame", "headers")


class FakeStomp:
    """A stomp connection; 'broker' decides how the fake broker reacts to a frame with a receipt."""

    def __init__(self, broker="confirm", connected=True):
        self.broker = broker
        self.connected = connected
        self.frames = []
        self.listener = None

    def set_listener(self, name, listener):
        self.listener = listener

    def is_connected(self):
        return self.connected

    def send(self, destination, body, content_type, headers):
        if self.broker == "raise":
            raise RuntimeError("socket closed")
        self.frames.append((destination, json.loads(body), headers))
        receipt = headers.get("receipt")
        if receipt is None:
            return
        if self.broker == "confirm":
            self.listener.on_receipt(Frame({"receipt-id": receipt}))
        elif self.broker == "confirm-other":
            self.listener.on_receipt(Frame({"receipt-id": "someone-else"}))
        elif self.broker == "disconnect":
            self.listener.on_disconnected()
        elif self.broker == "no-heartbeat":
            self.listener.on_heartbeat_timeout()
        elif self.broker == "error":
            self.listener.on_error(Frame({"message": "User is not authorized to write to: topic://x"}))
        # "silent": no answer at all


def sender_with(broker, **kwargs):
    stomp = FakeStomp(broker, **kwargs)
    return AmqSender(stomp, timeout=0.2), stomp


def queue(sender, n):
    for i in range(n):
        sender.send(destination="/topic/test", body=json.dumps({"n": i}), content_type="application/json")


# --- AmqSender ---------------------------------------------------------------------------------

def test_confirmed_batch_asks_one_receipt_on_the_last_record():
    sender, stomp = sender_with("confirm")
    queue(sender, 3)
    sender.confirm()
    assert [body["n"] for _, body, _ in stomp.frames] == [0, 1, 2]
    assert [("receipt" in headers) for _, _, headers in stomp.frames] == [False, False, True]
    assert sender.pending == []


def test_nothing_pending_sends_nothing():
    sender, stomp = sender_with("silent")
    sender.confirm()
    assert stomp.frames == []


@pytest.mark.parametrize("broker, message", [
    ("silent", "did not confirm 2 records"),
    ("confirm-other", "did not confirm 2 records"),
    ("disconnect", "connection to the broker was lost"),
    ("no-heartbeat", "no heart-beat in time"),
    ("error", "User is not authorized"),
    ("raise", "sending failed: socket closed"),
])
def test_unconfirmed_batch_raises(broker, message):
    sender, _ = sender_with(broker)
    queue(sender, 2)
    with pytest.raises(DeliveryError, match=message):
        sender.confirm()


def test_lost_connection_sends_nothing():
    sender, stomp = sender_with("confirm", connected=False)
    queue(sender, 2)
    with pytest.raises(DeliveryError, match="not connected"):
        sender.confirm()
    assert stomp.frames == []


def test_disconnect_after_the_receipt_keeps_the_batch_confirmed():
    sender, _ = sender_with("confirm")
    queue(sender, 1)
    sender.confirm()
    sender.on_disconnected()        # e.g. at shutdown


def test_a_new_batch_after_a_lost_connection_fails():
    sender, stomp = sender_with("confirm")
    queue(sender, 1)
    sender.confirm()
    stomp.connected = False
    sender.on_disconnected()
    queue(sender, 1)
    with pytest.raises(DeliveryError, match="not connected"):
        sender.confirm()


# --- the batch loop ----------------------------------------------------------------------------

class EndOfTest(Exception):
    pass


class FakeConsumer:
    """Returns the given batches from poll(), then ends the loop; records commit() calls."""

    def __init__(self, batches):
        self.batches = list(batches)
        self.commits = 0
        self.start_commits = []
        self.looked_up = []

    def poll(self, timeout_ms, max_records):
        if not self.batches:
            raise EndOfTest()
        return self.batches.pop(0)

    def commit(self, offsets=None):
        if self.commit_error:
            raise self.commit_error
        if offsets is None:
            self.commits += 1
        else:
            self.start_commits.append({tp: o.offset for tp, o in offsets.items()})

    # a group that has committed before; partitions are not modelled
    commit_error = None
    partitions = {}
    start_commits = ()

    def assignment(self):
        return set(self.partitions)

    def committed(self, tp):
        self.looked_up.append(tp)
        return self.partitions[tp]["committed"]

    def position(self, tp):
        return self.partitions[tp]["end"]


def billing_consumer(fake):
    """A BillingConsumer around a fake KafkaConsumer, without connecting."""
    consumer = wlcgConverter.BillingConsumer.__new__(wlcgConverter.BillingConsumer)
    consumer.consumer = fake
    consumer.checked = set()
    return consumer


def kafka_batch(*records):
    return {"partition-0": [Message(r) for r in records]}


def run_loop(conf, sender, batches):
    consumer = billing_consumer(FakeConsumer(batches))
    converter = wlcgConverter.WlcgConverter(conf, sender=sender)
    try:
        consumer.run(converter)
    except EndOfTest:
        pass
    return consumer.consumer


Record = namedtuple("Record", "value offset")
P0, P1 = TopicPartition("billing-test", 0), TopicPartition("billing-test", 1)


def new_group(*batches):
    """Two partitions this group never committed: 0 ends at offset 100, 1 at 50."""
    fake = FakeConsumer(batches)
    fake.partitions = {P0: {"committed": None, "end": 100}, P1: {"committed": None, "end": 50}}
    return fake


def test_a_new_group_commits_its_start_before_the_first_batch():
    sender, _ = sender_with("silent")
    fake = new_group({P0: [Record(billing_record(), 100), Record(billing_record(), 101)]})
    consumer = billing_consumer(fake)
    with pytest.raises(DeliveryError):
        consumer.run(wlcgConverter.WlcgConverter(amq_config(), sender=sender))
    # the batch was not delivered, but the restart begins at its first message, not at the new end
    assert fake.start_commits == [{P0: 100, P1: 50}]
    assert fake.commits == 0


def test_the_start_is_checked_once_per_partition():
    fake = new_group({P0: [Record(billing_record(), 100)]}, {}, {P1: [Record(billing_record(), 50)]})
    run_loop_with(fake, make_config())
    assert fake.start_commits == [{P0: 100, P1: 50}]
    assert sorted(fake.looked_up) == [P0, P1]
    assert fake.commits == 2            # the empty poll commits nothing


def test_an_unknown_position_is_checked_again_at_the_next_poll():
    fake = new_group({}, {})
    fake.partitions[P1]["end"] = None
    run_loop_with(fake, make_config())
    assert fake.start_commits == [{P0: 100}]
    assert sorted(fake.looked_up) == [P0, P1, P1]


def test_a_group_that_committed_before_commits_no_start():
    fake = new_group({P0: [Record(billing_record(), 7)]})
    fake.partitions = {P0: {"committed": 7, "end": 100}}
    run_loop_with(fake, make_config())
    assert fake.start_commits == []
    assert fake.commits == 1


def run_loop_with(fake, conf):
    consumer = billing_consumer(fake)
    with pytest.raises(EndOfTest):
        consumer.run(wlcgConverter.WlcgConverter(conf))


def amq_config(**overrides):
    settings = {"send_data": True, "amq_host": "localhost", "amq_port_tls": "61123", "amq_topic": "/topic/test",
                "amq_ca_certs": __file__, "username": "u", "password": "p"}
    settings.update(overrides)
    return make_config(**settings)


def test_each_confirmed_batch_is_committed():
    sender, stomp = sender_with("confirm")
    consumer = run_loop(amq_config(), sender, [kafka_batch(billing_record(), billing_record()), {},
                                               kafka_batch(billing_record())])
    assert consumer.commits == 2          # the empty poll commits nothing
    assert len(stomp.frames) == 3


def test_unconfirmed_batch_is_not_committed():
    sender, _ = sender_with("silent")
    consumer = billing_consumer(FakeConsumer([kafka_batch(billing_record())]))
    with pytest.raises(DeliveryError):
        consumer.run(wlcgConverter.WlcgConverter(amq_config(), sender=sender))
    assert consumer.consumer.commits == 0


def test_batch_without_records_to_send_is_committed():
    sender, stomp = sender_with("silent")
    consumer = run_loop(amq_config(), sender, [kafka_batch(billing_record(top={"msgType": "transfer"}), None)])
    assert (consumer.commits, stomp.frames) == (1, [])


def test_local_dump_failure_stops_before_sending_or_committing(tmp_path):
    # before, an unwritable dump file made the record vanish without a log line
    sender, stomp = sender_with("confirm")
    conf = amq_config(local_dump=True, path_to_converted_json_file=str(tmp_path / "missing-dir" / "out.json"))
    consumer = billing_consumer(FakeConsumer([kafka_batch(billing_record())]))
    with pytest.raises(OSError):
        consumer.run(wlcgConverter.WlcgConverter(conf, sender=sender))
    assert (consumer.consumer.commits, stomp.frames) == (0, [])


def test_without_send_data_the_batch_is_committed_after_the_dump(tmp_path):
    dump = tmp_path / "out.json"
    conf = make_config(local_dump=True, path_to_converted_json_file=str(dump))
    consumer = run_loop(conf, None, [kafka_batch(billing_record(), billing_record())])
    assert consumer.commits == 1
    assert len(dump.read_text().splitlines()) == 2


def test_a_stop_request_finishes_the_batch_in_progress(tmp_path):
    dump = tmp_path / "out.json"
    conf = make_config(local_dump=True, path_to_converted_json_file=str(dump))
    consumer = billing_consumer(FakeConsumer([kafka_batch(billing_record(), billing_record()),
                                              kafka_batch(billing_record())]))
    converter = wlcgConverter.WlcgConverter(conf)
    process = converter.process

    def process_while_stop_is_requested(message):
        consumer.stopping = True        # as if SIGTERM arrived in the middle of the batch
        process(message)

    converter.process = process_while_stop_is_requested
    consumer.run(converter)
    assert consumer.consumer.commits == 1
    assert len(dump.read_text().splitlines()) == 2
    assert len(consumer.consumer.batches) == 1      # the next batch is left for the next start


def test_the_loop_counts_the_messages_read_since_the_last_commit():
    consumer = billing_consumer(FakeConsumer([kafka_batch(billing_record()),
                                              kafka_batch(billing_record(), billing_record())]))
    converter = wlcgConverter.WlcgConverter(make_config())
    consumer.consumer.batches.append({})
    process = converter.process
    seen = []

    def process_and_look(message):
        seen.append(consumer.uncommitted)
        process(message)

    converter.process = process_and_look
    with pytest.raises(EndOfTest):
        consumer.run(converter)
    assert seen == [1, 2, 2]
    assert consumer.uncommitted == 0        # everything read was committed


def test_a_failed_commit_leaves_the_batch_counted():
    consumer = billing_consumer(FakeConsumer([kafka_batch(billing_record(), billing_record())]))
    consumer.consumer.commit_error = KafkaTimeoutError("commit timed out")
    with pytest.raises(KafkaTimeoutError):
        consumer.run(wlcgConverter.WlcgConverter(make_config()))
    assert consumer.uncommitted == 2


def test_the_deserializer_is_a_kafka_python_deserializer():
    deserializer = wlcgConverter.BillingDeserializer()
    assert isinstance(deserializer, Deserializer)
    assert deserializer.deserialize("billing", [], b'{"msgType": "request"}') == {"msgType": "request"}
    assert deserializer.deserialize("billing", [], b"not json") is None


# --- main --------------------------------------------------------------------------------------

def run_main(monkeypatch, tmp_path, failure=None, consumer_class=None, uncommitted=0):
    class StoppingConsumer:
        def __init__(self, **kwargs):
            self.uncommitted = uncommitted

        def run(self, converter):
            raise failure

    monkeypatch.setattr(wlcgConverter, "BillingConsumer", consumer_class or StoppingConsumer)
    monkeypatch.setattr(wlcgConverter, "load_registry", lambda url, cache_file: None)
    raw = {"kafka_broker_incoming": ["localhost:9092"], "topic": "t", "instance": "i",
           "server_site": "DESY-HH", "server_version": "10.2.5",
           "config::logging": {"version": 1, "disable_existing_loggers": False}}
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(raw))
    monkeypatch.setattr(sys, "argv", ["wlcgConverter", str(config)])
    wlcgConverter.main()


def test_main_exits_1_when_a_batch_is_not_confirmed(monkeypatch, tmp_path, caplog):
    with caplog.at_level(logging.ERROR, logger="wlcgConverter"), pytest.raises(SystemExit) as exit_info:
        run_main(monkeypatch, tmp_path, DeliveryError("the connection to the broker was lost"), uncommitted=500)
    assert exit_info.value.code == 1
    assert caplog.messages == ["Stopped: the connection to the broker was lost; "
                               "the 500 messages read since the last commit are read again at the next start."]


def test_main_logs_a_kafka_outage_in_one_line(monkeypatch, tmp_path, caplog):
    with caplog.at_level(logging.ERROR, logger="wlcgConverter"), pytest.raises(SystemExit) as exit_info:
        run_main(monkeypatch, tmp_path, KafkaTimeoutError("Timeout after 30000 ms"))
    assert exit_info.value.code == 1
    assert caplog.messages == ["Stopped: Kafka error: KafkaTimeoutError: Timeout after 30000 ms; "
                               "no batch was in progress."]
    assert caplog.records[0].exc_info is None       # no traceback for an outage


def test_main_exits_1_on_an_unexpected_error_with_a_traceback(monkeypatch, tmp_path, caplog):
    with caplog.at_level(logging.ERROR, logger="wlcgConverter"), pytest.raises(SystemExit) as exit_info:
        run_main(monkeypatch, tmp_path, OSError("No space left on device"), uncommitted=3)
    assert exit_info.value.code == 1
    assert caplog.messages == ["Stopped by an unexpected error; "
                               "the 3 messages read since the last commit are read again at the next start."]
    assert "No space left on device" in caplog.text
    assert caplog.records[0].exc_info is not None


def test_ctrl_c_ends_main_normally(monkeypatch, tmp_path):
    run_main(monkeypatch, tmp_path, KeyboardInterrupt())


def signalled_consumer(events, *signals):
    """A consumer whose run() receives the given signals, then returns once stopping is set."""
    class SignalledConsumer:
        stopping = False
        uncommitted = 0

        def __init__(self, **kwargs):
            pass

        def run(self, converter):
            for s in signals:
                signal.raise_signal(s)
            events.append(("run returned", self.stopping))

        def close(self):
            events.append(("close",))

    return SignalledConsumer


def test_sigterm_lets_main_finish_the_batch_and_exit_0(monkeypatch, tmp_path, caplog):
    events = []
    with caplog.at_level(logging.INFO, logger="wlcgConverter"):
        run_main(monkeypatch, tmp_path, consumer_class=signalled_consumer(events, signal.SIGTERM))
    assert events == [("run returned", True), ("close",)]
    assert "Received SIGTERM: stopping after the current batch." in caplog.text


def test_a_second_signal_stops_main_at_once(monkeypatch, tmp_path, caplog):
    events = []
    with caplog.at_level(logging.INFO, logger="wlcgConverter"):
        run_main(monkeypatch, tmp_path, consumer_class=signalled_consumer(events, signal.SIGTERM, signal.SIGINT))
    assert events == []
    assert "Stopped at once by a second stop signal" in caplog.text
