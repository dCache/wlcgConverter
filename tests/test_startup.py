"""Startup and shutdown of main(): Kafka unreachable, and the broker connection when send_data is on."""

import logging
import os
import signal
import sys

import pytest
import yaml

import wlcgConverter
from wlcg import __version__


def test_unreachable_kafka_exits_1_with_a_clear_message(monkeypatch, tmp_path, caplog):
    def unreachable(*args, **kwargs):
        raise RuntimeError("Unable to bootstrap from ['localhost:1']")

    monkeypatch.setattr(wlcgConverter, "KafkaConsumer", unreachable)
    monkeypatch.setattr(wlcgConverter, "load_registry", lambda url, cache_file: None)
    raw = {"kafka_broker_incoming": ["localhost:1"], "topic": "t", "instance": "i",
           "server_site": "DESY-HH", "server_version": "10.2.5",
           "config::logging": {"version": 1, "disable_existing_loggers": False}}
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(raw))
    monkeypatch.setattr(sys, "argv", ["wlcgConverter", str(config)])

    with caplog.at_level(logging.ERROR, logger="wlcgConverter"), pytest.raises(SystemExit) as exit_info:
        wlcgConverter.main()
    assert exit_info.value.code == 1
    assert "Could not connect to Kafka at ['localhost:1']: Unable to bootstrap" in caplog.text
    assert "batch" not in caplog.text


def test_main_connects_to_the_broker_and_disconnects_at_the_end(monkeypatch, tmp_path, caplog):
    calls = []

    class FakeStomp:
        def __init__(self, hosts, heartbeats=(0, 0)):
            calls.append(("connection", hosts, heartbeats))

        def set_listener(self, name, listener):
            calls.append(("listener", type(listener).__name__))

        def set_ssl(self, **kwargs):
            calls.append(("set_ssl", kwargs["ca_certs"]))

        def connect(self, *args, **kwargs):
            calls.append(("connect", args))

        def is_connected(self):
            return True

        def disconnect(self):
            calls.append(("disconnect",))

    class StoppedByCtrlC:
        uncommitted = 0

        def __init__(self, **kwargs):
            pass

        def run(self, converter):
            calls.append(("run", type(converter.sender).__name__))
            # an admin asking for the status line while the converter runs
            os.kill(os.getpid(), signal.SIGUSR1)
            raise KeyboardInterrupt()

    monkeypatch.setattr(wlcgConverter.stomp, "Connection12", FakeStomp)
    monkeypatch.setattr(wlcgConverter, "BillingConsumer", StoppedByCtrlC)
    monkeypatch.setattr(wlcgConverter, "load_registry", lambda url, cache_file: None)
    ca = tmp_path / "ca.pem"
    ca.write_text("dummy")
    raw = {"kafka_broker_incoming": ["localhost:9092"], "topic": "t", "instance": "i",
           "server_site": "DESY-HH", "server_version": "10.2.5",
           "send_data": True, "amq_host": "broker.example.org", "amq_port_tls": "61123",
           "amq_topic": "/topic/test", "amq_ca_certs": str(ca), "username": "u", "password": "p",
           "config::logging": {"version": 1, "disable_existing_loggers": False}}
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(raw))
    monkeypatch.setattr(sys, "argv", ["wlcgConverter", str(config)])

    with caplog.at_level(logging.INFO, logger="wlcgConverter"):
        wlcgConverter.main()
    assert "wlcgConverter %s starting: input kafka, sending to the AMQ broker on." % __version__ in caplog.text
    assert "0 billing messages read" in caplog.text and "Now: connecting to the AMQ broker" in caplog.text
    assert calls == [
        ("connection", [("broker.example.org", 61123)], (10000, 10000)),
        ("set_ssl", str(ca)),
        ("connect", ("u", "p")),
        ("listener", "AmqSender"),
        ("run", "AmqSender"),
        ("disconnect",),
    ]


def test_unreachable_broker_exits_1_with_one_line(monkeypatch, tmp_path, caplog):
    closed = []

    class Unreachable:
        def __init__(self, hosts, heartbeats=(0, 0)):
            pass

        def set_ssl(self, **kwargs):
            pass

        def connect(self, *args, **kwargs):
            raise wlcgConverter.stomp.exception.ConnectFailedException()

    class Source:
        def __init__(self, **kwargs):
            pass

        def close(self):
            closed.append(True)

    monkeypatch.setattr(wlcgConverter.stomp, "Connection12", Unreachable)
    monkeypatch.setattr(wlcgConverter, "BillingConsumer", Source)
    monkeypatch.setattr(wlcgConverter, "load_registry", lambda url, cache_file: None)
    ca = tmp_path / "ca.pem"
    ca.write_text("dummy")
    raw = {"kafka_broker_incoming": ["localhost:9092"], "topic": "t", "instance": "i",
           "server_site": "DESY-HH", "server_version": "10.2.5",
           "send_data": True, "amq_host": "broker.example.org", "amq_port_tls": "61123",
           "amq_topic": "/topic/test", "amq_ca_certs": str(ca), "username": "u", "password": "p",
           "config::logging": {"version": 1, "disable_existing_loggers": False}}
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(raw))
    monkeypatch.setattr(sys, "argv", ["wlcgConverter", str(config)])

    with caplog.at_level(logging.INFO, logger="wlcgConverter"), pytest.raises(SystemExit) as exit_info:
        wlcgConverter.main()
    assert exit_info.value.code == 1
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [r.getMessage() for r in errors] == [
        "Could not connect to the AMQ broker broker.example.org:61123: ConnectFailedException"]
    assert errors[0].exc_info is None
    assert closed == [True]
