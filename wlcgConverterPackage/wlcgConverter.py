#!/usr/bin/env python3
"""
wlcgConverter reads dCache billing records from Kafka or from dCache's JSON billing
files, converts each xroot transfer into
one WLCG transfer-monitoring record (docs/RECORD.md) and sends the records to the AMQ
broker over verified TLS.

The version is wlcg.__version__ (wlcgConverter --version). Author: anastasiia.chub@desy.de
Original author (version 1): sandro.grizzo@desy.de
"""

import argparse
import datetime
import json
import logging
import logging.config
import os
import signal
import sys
import threading
import time
import uuid

import stomp
import yaml
from kafka import KafkaConsumer
from kafka.errors import KafkaError
from kafka.serializer import Deserializer
from kafka.structs import OffsetAndMetadata

from wlcg import __version__
from wlcg.config import Config, ConfigError
from wlcg.files import BillingFileError, BillingFiles, BillingFormatError
from wlcg.net import match_networks, parse_ip
from wlcg.schema import build_record
from wlcg.scitags import load_registry

logger = logging.getLogger('wlcgConverter')

# billing messages read and confirmed together; one broker round trip per batch
BATCH_SIZE = 500
RECEIPT_TIMEOUT_SECONDS = 60
# STOMP heart-beats in ms, both ways, if the broker agrees: a connection dropped without a
# close (e.g. by a firewall) is noticed within 1.5 times that, not only at the next batch
HEARTBEAT_MS = 10000
# how often run() logs the status line; SIGUSR1 logs it at any time
REPORT_SECONDS = 3600


class Status:
    """
    What the converter did since the last report and what it is doing now. run() logs it
    once an hour; SIGUSR1 (systemctl kill -s USR1 wlcgConverter) logs it at once, also while
    the loop waits for Kafka or the broker.
    """

    def __init__(self, sending, clock=time.monotonic, now=datetime.datetime.now):
        self.sending = sending
        self.clock, self.now = clock, now
        self.activity, self.activity_since = "starting", now()
        self.last_commit = None
        self._new_period()

    def _new_period(self):
        self.period_start, self.period_since = self.clock(), self.now()
        self.read = self.records = self.sent = self.skipped = 0

    def doing(self, activity):
        """What the converter does now; the time is kept while the activity stays the same."""
        if activity != self.activity:
            self.activity, self.activity_since = activity, self.now()

    def committed(self, read, counts):
        """A batch of read billing messages was committed, with the converter's counts for it."""
        self.read += read
        self.records += counts["records"]
        self.sent += counts["sent"]
        self.skipped += counts["skipped"]
        self.last_commit = self.now()

    def line(self):
        sent = "%d sent to the AMQ broker" % self.sent if self.sending else "none sent (send_data is off)"
        last = self.last_commit.strftime("%Y-%m-%d %H:%M:%S") if self.last_commit else "none yet"
        return ("Since %s: %d billing messages read, %d records converted, %s, %d skipped; last batch committed: "
                "%s. Now: %s, since %s." % (self.period_since.strftime("%Y-%m-%d %H:%M:%S"), self.read,
                                            self.records, sent, self.skipped, last, self.activity,
                                            self.activity_since.strftime("%Y-%m-%d %H:%M:%S")))

    def report_if_due(self):
        """Log the line and start a new period once REPORT_SECONDS have passed."""
        if self.clock() - self.period_start >= REPORT_SECONDS:
            logger.info(self.line())
            self._new_period()


class DeliveryError(Exception):
    """The AMQ broker did not confirm a batch of records."""


def decode_message(value):
    """Kafka value deserializer: the billing JSON, or None if the message is not JSON."""
    try:
        return json.loads(value.decode('utf-8'))
    except (AttributeError, UnicodeDecodeError, ValueError):
        # raising here would kill the consumer loop, and a restart would hit the same offset
        return None


class BillingDeserializer(Deserializer):
    """decode_message() in the form kafka-python expects for value_deserializer."""

    def deserialize(self, topic, headers, data):
        return decode_message(data)


def is_wanted(record, protocol):
    """A door request record of the configured protocol; null levels count as absent."""
    mover = record.get("moverInfo") or {}
    protocol_info = mover.get("protocolInfo") if isinstance(mover, dict) else None
    protocol_info = protocol_info if isinstance(protocol_info, dict) else {}
    return record.get("msgType") == "request" and protocol_info.get("protocol") == protocol


class WlcgConverter:
    """
    Turns billing messages into WLCG records and hands them to the outputs.

    process() converts one message, appends the record to the local file and queues it
    with the sender; deliver() makes the sender send the queued records of the batch and
    wait for the broker's confirmation. sender is an AmqSender, or None without send_data.
    """

    def __init__(self, conf, sender=None, registry=None, status=None):
        self.conf = conf
        self.sender = sender
        self.registry = registry
        self.status = status or Status(conf["send_data"])
        self.start_batch()

    def start_batch(self):
        """Reset the counts of the current batch, which run() adds to the status after the commit."""
        self.counts = {"records": 0, "sent": 0, "skipped": 0}

    def process(self, message):
        """Convert one billing message and pass the record to the outputs; other messages are skipped."""
        billing = message.value
        if not isinstance(billing, dict):
            # not JSON at all (decode_message gave None), or JSON that is not an object
            logger.warning("Skipped a billing message that is not a JSON object.")
            self.counts["skipped"] += 1
            return
        # failed transfers are converted too, with their native status code and message
        if not is_wanted(billing, self.conf["protocol"]):
            return

        try:
            record = build_record(billing, self.conf, self.registry)
        except Exception:
            # one malformed record must not stop the converter; output errors below still do.
            # Log only non-personal context: the billing record holds the user's DN and email.
            logger.exception("Skipped a billing record that could not be converted "
                             "(pnfsid=%s, date=%s, cell=%s)", billing.get("pnfsid"),
                             billing.get("date"), billing.get("cellName"))
            self.counts["skipped"] += 1
            return

        if self.conf["local_dump"]:
            with open(self.conf["path_to_converted_json_file"], 'a') as dump_file:
                json.dump(record, dump_file)
                dump_file.write('\n')
        self.counts["records"] += 1

        if self.conf["send_data"] and self._passes_ip_filter(billing):
            body = json.dumps(record)
            self.sender.send(destination=self.conf["amq_topic"], body=body, content_type='application/json')
            self.counts["sent"] += 1
            logger.debug("Queued for the AMQ broker: %s", body)

    def deliver(self):
        """Send the records of the current batch and wait until the broker confirms them."""
        if self.conf["send_data"]:
            self.sender.confirm()

    def _passes_ip_filter(self, billing):
        """
        False when ip_filter_is_active and the client is in a filter subnet (IPv4-mapped
        addresses count as IPv4), or its address cannot be read: then it cannot be shown
        to be outside them.
        """
        if not self.conf["ip_filter_is_active"]:
            return True
        protocol_info = (billing.get("moverInfo") or {}).get("protocolInfo") or {}
        client = parse_ip(protocol_info.get("host"))
        return client is not None and match_networks(client, self.conf.ip_filter_networks) is None


class AmqSender(stomp.ConnectionListener):
    """
    Collects the records of one Kafka batch and sends them in confirm(). The last record
    asks the broker for a receipt; the broker handles the frames of a connection in order,
    so that receipt confirms the whole batch. A send into a dropped connection can look
    successful, so only the receipt counts as delivered.
    """

    def __init__(self, connection, timeout=RECEIPT_TIMEOUT_SECONDS):
        self.connection = connection
        self.timeout = timeout
        self.pending = []
        self._receipt = None
        self._problem = None
        self._answered = threading.Event()
        connection.set_listener("wlcgConverter-receipts", self)

    def send(self, destination, body, content_type):
        """Queue a record; confirm() sends it."""
        self.pending.append((destination, body, content_type))

    def confirm(self):
        """Send the pending records; raise DeliveryError unless the broker confirms them."""
        if not self.pending:
            return
        frames, self.pending = self.pending, []
        self._receipt = "wlcgConverter-%s" % uuid.uuid4().hex
        self._problem = None
        self._answered.clear()
        try:
            if not self.connection.is_connected():
                raise DeliveryError("not connected to the broker")
            for i, (destination, body, content_type) in enumerate(frames):
                headers = {"receipt": self._receipt} if i == len(frames) - 1 else {}
                self.connection.send(destination=destination, body=body, content_type=content_type, headers=headers)
        except DeliveryError:
            raise
        except Exception as e:
            raise DeliveryError("sending failed: %s" % e)
        if not self._answered.wait(self.timeout):
            raise DeliveryError("the broker did not confirm %d records within %d s" % (len(frames), self.timeout))
        if self._problem:
            raise DeliveryError(self._problem)
        logger.debug("The broker confirmed %d records.", len(frames))

    def on_receipt(self, frame):
        """stomp.py callback: the broker confirmed a frame."""
        if frame.headers.get("receipt-id") == self._receipt:
            self._answered.set()

    def on_error(self, frame):
        """stomp.py callback: the broker answered with an ERROR frame."""
        if not self._answered.is_set():
            self._problem = "the broker answered with an error: %s" % frame.headers.get("message", "")
            self._answered.set()

    def on_disconnected(self):
        """stomp.py callback: the connection to the broker is gone."""
        if not self._answered.is_set():
            self._problem = "the connection to the broker was lost"
            self._answered.set()

    def on_heartbeat_timeout(self):
        """stomp.py callback: no heart-beat from the broker in time; stomp.py has closed the connection."""
        if not self._answered.is_set():
            self._problem = "the broker sent no heart-beat in time"
            self._answered.set()


def connect_to_broker(conf):
    """
    Open the STOMP connection to the AMQ broker: always TLS to amq_port_tls, with the
    broker's certificate and host name verified against amq_ca_certs. Logs in with the
    host certificate if path_to_cert and path_to_key are set, else with username and
    password. Config has checked these settings at startup.
    """
    broker = [(conf["amq_host"], int(conf["amq_port_tls"]))]
    connection = stomp.Connection12(broker, heartbeats=(HEARTBEAT_MS, HEARTBEAT_MS))

    # ssl_version is left to stomp.py: its default (PROTOCOL_TLS_CLIENT) checks the host name,
    # while an explicit PROTOCOL_TLSv1_2 context does not. Without ca_certs, stomp.py skips
    # the certificate and host name checks.
    if "path_to_cert" in conf and "path_to_key" in conf:
        connection.set_ssl(for_hosts=broker, key_file=conf["path_to_key"], cert_file=conf["path_to_cert"],
                           ca_certs=conf["amq_ca_certs"])
        connection.connect(wait=True)
        logger.info("Connected to the AMQ broker %s:%s with the host certificate.", *broker[0])
    elif "username" in conf and "password" in conf:
        # the password, like the records, is only sent over TLS
        connection.set_ssl(for_hosts=broker, ca_certs=conf["amq_ca_certs"])
        connection.connect(conf["username"], conf["password"], wait=True)
        logger.info("Connected to the AMQ broker %s:%s with username and password.", *broker[0])
    else:
        raise ConfigError("no broker login configured: set path_to_cert and path_to_key, or username and password")
    return connection


class BatchSource:
    """
    Where billing messages come from. Subclasses give poll() (a list of messages, each with
    the decoded billing record as .value), commit() and close(); run() is the same for all.
    """

    # set by main()'s signal handler; run() checks it between batches
    stopping = False
    # messages read since the last commit; main() reports them when the loop stops on an error
    uncommitted = 0

    def run(self, converter):
        """
        Process messages batch by batch. A batch is committed only after its records are
        written and confirmed by the broker. Any error ends the loop before the commit, so
        after a restart the batch is read and sent again: a batch can arrive twice, but no
        record is lost. Returns once stopping is set, after the batch in progress has been
        written, confirmed and committed.
        """
        status = converter.status
        while not self.stopping:
            status.report_if_due()
            status.doing("waiting for billing messages")
            batch = self.poll()
            if not batch:
                continue
            self.uncommitted = len(batch)
            status.doing("converting %d billing messages" % len(batch))
            converter.start_batch()
            for message in batch:
                converter.process(message)
            if converter.counts["sent"]:
                status.doing("waiting for the AMQ broker to confirm %d records" % converter.counts["sent"])
            converter.deliver()
            status.doing("committing a batch of %d billing messages" % len(batch))
            self.commit()
            self.uncommitted = 0
            status.committed(len(batch), converter.counts)
        logger.info("Stopped after the last batch was committed.")


class BillingConsumer(BatchSource):
    """Reads the billing topic from Kafka in batches and commits a batch only after it is delivered."""

    def __init__(self, servers, topic, group_id, offset_reset='latest'):
        logger.info("Trying to connect to Kafka...")
        # A failure here is raised to main(), which stops with a clear message instead of
        # running without a consumer. Offsets are committed by run(), not automatically.
        self.consumer = KafkaConsumer(topic,
                                      auto_offset_reset=offset_reset,
                                      group_id=group_id,
                                      bootstrap_servers=servers,
                                      enable_auto_commit=False,
                                      value_deserializer=BillingDeserializer())
        # partitions whose start position was already checked by _commit_start()
        self.checked = set()
        logger.info("Connection to Kafka established.")

    def poll(self):
        """Up to BATCH_SIZE messages of all partitions; waits at most 1 s for the first."""
        batch = self.consumer.poll(timeout_ms=1000, max_records=BATCH_SIZE)
        self._commit_start(batch)
        return [message for messages in batch.values() for message in messages]

    def _commit_start(self, batch):
        """
        Commit where a partition starts if this group never committed it, e.g. at the first
        start with a new group, before its first batch is processed. Otherwise a first batch
        that is not delivered leaves nothing committed, the restart begins again at the then
        current end of the topic, and that batch and everything written meanwhile are skipped.
        """
        start = {}
        for tp in self.consumer.assignment():
            if tp in self.checked:
                continue
            if self.consumer.committed(tp) is None:
                messages = batch.get(tp)
                offset = messages[0].offset if messages else self.consumer.position(tp)
                if offset is None:
                    # the position is not known yet: check this partition again at the next poll
                    continue
                start[tp] = OffsetAndMetadata(offset, "", -1)
            self.checked.add(tp)
        if start:
            self.consumer.commit(start)
            logger.info("New consumer group: starting at the end of partition(s) %s of the topic.",
                        ", ".join(str(tp.partition) for tp in sorted(start)))

    def commit(self):
        """Commit the offsets of everything polled so far."""
        self.consumer.commit()

    def close(self):
        """Leave the consumer group; nothing is committed here."""
        self.consumer.close()


class BillingFileSource(BillingFiles, BatchSource):
    """Reads dCache's JSON billing files; a batch's read positions are saved only after it is delivered."""


def open_source(conf):
    """The billing source chosen by 'input'. Exits 1 if it cannot be opened, 2 if a restart cannot help."""
    if conf["input"] == "file":
        try:
            return BillingFileSource(conf["billing_dir"], conf["protocol"], BATCH_SIZE)
        except (BillingFormatError, ValueError) as e:
            # text-format billing files or damaged read positions: a restart would fail the same way
            logger.error("Cannot read the billing files: %s", e)
            sys.exit(2)
        except OSError as e:
            logger.error("Cannot read the billing files in %s: %s", conf["billing_dir"], e)
            sys.exit(1)
    try:
        return BillingConsumer(servers=conf["kafka_broker_incoming"],
                               topic=conf["topic"],
                               group_id="wlcgConverter-{}-consumer".format(conf["instance"]))
    except Exception as e:
        # exit 1, not 2: Kafka may be back at the next start
        logger.error("Could not connect to Kafka at %s: %s", conf["kafka_broker_incoming"], e)
        sys.exit(1)


def resend_note(source):
    """What happens to the messages read since the last commit, for the final log line."""
    if source.uncommitted:
        return "the %d messages read since the last commit are read again at the next start" % source.uncommitted
    return "no batch was in progress"


def main():
    """
    Start the converter. Exit codes: 2 for an invalid configuration or billing files that are
    not JSON (a restart cannot fix it), 1 when Kafka or the billing files cannot be read or a
    batch could not be delivered (a restart reads the batch again), 0 after SIGTERM
    (systemctl stop) or Ctrl-C.
    """
    # files the converter creates (log, dump, read positions, SciTag cache) are for its user only,
    # also where no systemd UMask=0077 applies, e.g. on a Docker volume
    os.umask(0o077)
    parser = argparse.ArgumentParser(
        description='Read dCache billing records from Kafka or billing files and send one WLCG transfer-monitoring '
                    'record per xroot transfer to the AMQ broker.'
    )
    parser.add_argument(dest='path_to_config', help='path to wlcgConverter_config.yaml', type=str)
    parser.add_argument('--version', action='version', version='wlcgConverter %s' % __version__)
    args = parser.parse_args()

    # until config::logging is applied, these errors go to stderr (the journal under systemd);
    # all of them exit 2: a restart reads the same file and fails the same way
    try:
        with open(args.path_to_config, 'r') as config_file:
            raw_config = yaml.safe_load(config_file) or {}
    except (OSError, yaml.YAMLError) as e:
        logger.error("Could not read the configuration %s: %s", args.path_to_config, e)
        sys.exit(2)
    if not isinstance(raw_config, dict):
        logger.error("Invalid configuration in %s: the file must hold a YAML mapping", args.path_to_config)
        sys.exit(2)
    try:
        logging.config.dictConfig(raw_config["config::logging"])
    except KeyError:
        logger.error("Invalid configuration in %s: the section config::logging is missing; copy it from the "
                     "example wlcgConverter_config.yaml", args.path_to_config)
        sys.exit(2)
    except (ValueError, TypeError, AttributeError, ImportError) as e:
        logger.error("Invalid configuration in %s: config::logging: %s", args.path_to_config, e)
        sys.exit(2)

    # empty values are dropped, missing or invalid settings stop the converter
    try:
        conf = Config(raw_config)
    except ConfigError as e:
        logger.error("Invalid configuration in %s: %s", args.path_to_config, e)
        sys.exit(2)

    if conf["verbose"]:
        logger.setLevel('DEBUG')
    logger.info("wlcgConverter %s starting: input %s, sending to the AMQ broker %s.",
                __version__, conf["input"], "on" if conf["send_data"] else "off")

    # SIGUSR1 logs the status line; set before connecting, since its default action ends the process
    status = Status(conf["send_data"])
    signal.signal(signal.SIGUSR1, lambda signum, frame: logger.info(status.line()))

    # SciTag names for the activity field; loaded once, never per record
    status.doing("loading the SciTag registry")
    registry = load_registry(conf.scitags_url, conf.scitags_cache_file)

    status.doing("opening the billing files" if conf["input"] == "file" else "connecting to Kafka")
    source = open_source(conf)

    connection = None
    sender = None
    if conf["send_data"]:
        status.doing("connecting to the AMQ broker")
        try:
            connection = connect_to_broker(conf)
        except stomp.exception.StompException as e:
            # exit 1, not 2: the broker may be reachable at the next start; nothing was read yet
            logger.error("Could not connect to the AMQ broker %s:%s: %s", conf["amq_host"], conf["amq_port_tls"],
                         str(e) or type(e).__name__)
            source.close()
            sys.exit(1)
        sender = AmqSender(connection)

    converter = WlcgConverter(conf, sender=sender, registry=registry, status=status)

    # SIGTERM and Ctrl-C only ask run() to stop, so the batch in progress is finished:
    # no line of the local dump is cut and no batch is sent twice. A second signal stops at once.
    def stop_after_batch(signum, frame):
        if source.stopping:
            raise KeyboardInterrupt()
        source.stopping = True
        logger.info("Received %s: stopping after the current batch.", signal.Signals(signum).name)

    signal.signal(signal.SIGTERM, stop_after_batch)
    signal.signal(signal.SIGINT, stop_after_batch)

    # runs until a stop signal, or until a batch cannot be delivered or read
    exit_code = 0
    try:
        source.run(converter)
        source.close()
    except KeyboardInterrupt:
        logger.info("Stopped at once by a second stop signal; %s.", resend_note(source))
    except DeliveryError as e:
        logger.error("Stopped: %s; %s.", e, resend_note(source))
        exit_code = 1
    except KafkaError as e:
        # an outage, not a bug: one line, since systemd retries every 30 s while it lasts
        logger.error("Stopped: Kafka error: %s; %s.", e, resend_note(source))
        exit_code = 1
    except BillingFileError as e:
        logger.error("Stopped: %s; %s.", e, resend_note(source))
        exit_code = 1
    except BillingFormatError as e:
        # systemd does not restart on exit code 2 (RestartPreventExitStatus)
        logger.error("Stopped: %s; %s.", e, resend_note(source))
        exit_code = 2
    except Exception:
        logger.exception("Stopped by an unexpected error; %s.", resend_note(source))
        exit_code = 1
    finally:
        # disconnecting a lost connection would wait for a receipt that never comes
        if connection is not None and connection.is_connected():
            connection.disconnect()
            logger.info("Disconnected from the AMQ broker.")
    if exit_code:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
