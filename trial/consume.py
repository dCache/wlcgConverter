#!/usr/bin/env python3
"""
Kafka check for the trial run: connects to the billing brokers, reads messages that
arrive from now on and prints how many there are of each msgType and protocol.

It joins no consumer group and commits nothing, so it leaves no trace in Kafka and
does not affect the converter's offsets. Uses kafka-python, as the converter does.

    venv/bin/python consume.py BROKER[,BROKER...] TOPIC [--count N] [--seconds S] [--dump FILE]

--dump writes the raw messages, one per line, to FILE (mode 0600). They contain
real DNs, e-mail addresses, IPs and paths: keep that file local and delete it after use.
"""

import argparse
import json
import logging
import os
import sys
import time
from collections import Counter

from kafka import KafkaConsumer, TopicPartition
from kafka.errors import KafkaError


def summary_key(value):
    """(msgType, protocol) of a billing message, or ("not JSON", "") if it cannot be decoded."""
    try:
        record = json.loads(value.decode("utf-8"))
    except (AttributeError, UnicodeDecodeError, ValueError):
        return "not JSON", ""
    if not isinstance(record, dict):
        return "not a JSON object", ""
    mover = record.get("moverInfo") if isinstance(record.get("moverInfo"), dict) else {}
    protocol_info = mover.get("protocolInfo") if isinstance(mover.get("protocolInfo"), dict) else {}
    return str(record.get("msgType")), str(protocol_info.get("protocol", "-"))


def main():
    parser = argparse.ArgumentParser(description="Read billing messages from Kafka and count them by msgType "
                                                 "and protocol. Joins no consumer group, commits nothing.")
    parser.add_argument("brokers", help="comma-separated host:port list, e.g. broker1:9092,broker2:9092")
    parser.add_argument("topic", help="the billing topic, e.g. billing")
    parser.add_argument("--count", type=int, default=1000, help="stop after this many messages (default 1000)")
    parser.add_argument("--seconds", type=int, default=300, help="stop after this many seconds (default 300)")
    parser.add_argument("--dump", metavar="FILE", help="also write the raw messages to FILE, one per line")
    args = parser.parse_args()

    # kafka-python's own warnings and errors (timeouts, refused connections, the address it
    # tried) say why a connection fails; without a handler Python would not show them
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    # keep the order of our lines and kafka-python's (stderr) also when the output is piped
    sys.stdout.reconfigure(line_buffering=True)

    brokers = [b.strip() for b in args.brokers.split(",") if b.strip()]
    print("Connecting to %s ..." % ", ".join(brokers))
    try:
        consumer = KafkaConsumer(bootstrap_servers=brokers, group_id=None, enable_auto_commit=False,
                                 auto_offset_reset="latest")
    except Exception as e:
        print("Could not connect to Kafka: %s" % e, file=sys.stderr)
        print("A timeout means the brokers' port cannot be reached from this host (firewall, network, "
              "or a different port).", file=sys.stderr)
        sys.exit(1)
    print("Connected.")

    try:
        partitions = consumer.partitions_for_topic(args.topic)
        if not partitions:
            print("Topic %r not found. Topics on this cluster: %s"
                  % (args.topic, ", ".join(sorted(consumer.topics())) or "none visible"), file=sys.stderr)
            consumer.close()
            sys.exit(1)
    except KafkaError as e:
        # connected to one broker, but the topic's metadata did not come: often a broker
        # address handed out by the cluster that this host cannot reach
        print("Could not look up topic %r: %s" % (args.topic, e), file=sys.stderr)
        print("The bootstrap broker answered, but the cluster's metadata did not arrive. Check that every "
              "broker name it hands out (see the messages above) resolves and can be reached from this host.",
              file=sys.stderr)
        consumer.close()
        sys.exit(1)
    # all partitions, read from the end: only messages that arrive from now on
    consumer.assign([TopicPartition(args.topic, p) for p in sorted(partitions)])
    consumer.seek_to_end()
    print("Topic %r has %d partitions. Reading up to %d messages or %d seconds; Ctrl-C stops earlier."
          % (args.topic, len(partitions), args.count, args.seconds))

    dump = None
    if args.dump:
        dump = os.fdopen(os.open(args.dump, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "wb")

    counts = Counter()
    total = 0
    deadline = time.monotonic() + args.seconds
    try:
        while total < args.count and time.monotonic() < deadline:
            batch = consumer.poll(timeout_ms=1000, max_records=args.count - total)
            for messages in batch.values():
                for message in messages:
                    total += 1
                    counts[summary_key(message.value)] += 1
                    if dump is not None and message.value is not None:
                        dump.write(message.value.rstrip(b"\n") + b"\n")
            if batch:
                print("  %d messages so far" % total)
    except KeyboardInterrupt:
        print("Stopped by Ctrl-C.")
    finally:
        consumer.close()
        if dump is not None:
            dump.close()

    print("\n%d messages read.\n" % total)
    if counts:
        print("%-20s %-12s %8s" % ("msgType", "protocol", "count"))
        for (msg_type, protocol), n in counts.most_common():
            print("%-20s %-12s %8d" % (msg_type, protocol, n))
    if args.dump:
        print("\nRaw messages written to %s. They contain personal data: delete the file after use." % args.dump)


if __name__ == "__main__":
    main()
