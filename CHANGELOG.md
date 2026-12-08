# Changelog

## 2.0.0 (unreleased)

### Record format

- Each xroot transfer is sent as one record in the WLCG transfer-monitoring format: times, operation, protocol and version, server technology, site, version and instance, source and destination IPs and sites, VO, activity, authentication method, file path, name and size, transferred volume, status code and message, storage-internal traffic and traffic scope. [docs/RECORD.md](docs/RECORD.md) describes every field.
- The v1 fields `bytes_in`, `bytes_out`, `status`, `error_category` and `ipv6` are no longer sent. `ipver` is now `ipv4`, `ipv6` or `unknown` instead of `4` or `6`. IPv6 addresses are written in their RFC 5952 form.
- Failed transfers are sent too, with their dCache status code and message. v1 sent successful transfers only.
- `activity` comes from the SciTag (`scitag.flow`) the client sent, looked up in the SciTags registry, which is loaded once at startup from scitags.org, a cache file or the copy included with the converter. The download is used only over https, also after a redirect.

### Configuration

- New obligatory settings: `server_site` and `server_version`. New optional settings: `server_technology`, `storage_instance`, `local_networks`, `file_name_strip_prefixes`, `scitags_url`, `scitags_cache_file`.
- The configuration is checked at startup. A missing or invalid setting stops the converter with exit code 2 and a message naming the setting; so does a config file that is missing, not valid YAML, or without a usable `config::logging` section. Blank `local_dump`, `send_data`, `verbose` and `ip_filter_is_active` mean `False`; blank `protocol` means `Xrootd`.

### Sending to CERN

- Records are only sent over TLS, to `amq_port_tls`; `amq_port` is no longer used. This also applies to username/password logins, which v1 sent unencrypted. `amq_port_tls` must be a port number (1-65535); this is checked at startup.
- The broker's certificate and host name are verified against the CA certificates in the new obligatory setting `amq_ca_certs`. v1 did not verify the broker.
- The IP filter now works: a client in the configured IPv4 or IPv6 subnet is not sent. In v1 the condition was always true, so every record was sent.
- The IP filter subnets are checked at startup: an invalid or half-set subnet stops the converter with exit code 2. One family is enough; v1 stopped with a `KeyError` when only one was set. IPv4-mapped client addresses are matched as IPv4, and while the filter is on, a record whose client address cannot be read is not sent.
- The broker connection asks for STOMP heart-beats every 10 seconds in both directions. If the broker agrees, a connection dropped without a close, e.g. by a firewall, is noticed after about 15 seconds instead of at the end of the 60-second wait for the next batch's receipt.
- Kafka offsets are committed only after the broker confirms a batch of records with a STOMP receipt. If a batch is not confirmed, the converter stops with exit code 1 and sends the batch again at the next start, so a record can arrive twice but is not lost. v1 let Kafka commit every 5 seconds whatever had been read: records sent into a dropped connection were lost without a log line.
- A broker that cannot be reached at startup is logged in one line instead of a traceback; the converter exits with code 1, so systemd tries again.
- A new consumer group (the first start) commits where it starts in each partition before its first batch, so a first batch that is not confirmed is read again at the next start instead of being skipped.

### Robustness and privacy

- Kafka messages that are not JSON, or not a billing record, are skipped. In v1 a message that was not JSON stopped the converter.
- A record that cannot be converted is logged, by pnfsid, date and cell, and skipped.
- A failing output, e.g. an unwritable local dump file, stops the converter with exit code 1 and a log message. v1 dropped such records silently, and did not send them to the broker either.
- `systemctl stop` (SIGTERM) and Ctrl-C finish the batch in progress: its records are written, sent and committed in Kafka, then the converter exits with code 0. A second signal stops it at once. v1 was ended in the middle of a batch, which could cut the last line of the local dump and send records again after the restart.
- A Kafka error that stops the converter, e.g. a timed-out offset commit, is logged in one line instead of a traceback. The last log line says how many messages read since the last commit are read again at the next start, or that no batch was in progress. Unexpected errors still log their traceback.
- The Kafka value deserializer implements `kafka.serializer.Deserializer`, so kafka-python no longer logs a `DeprecationWarning` at startup.
- The debug log no longer contains the raw billing record, which holds the user's DN and email.

### Billing files

- New setting `input`: `kafka` (the default) or `file`. With `input: file` the converter reads dCache's JSON billing files (`billing.format.json=true`) from the new setting `billing_dir` instead of Kafka, in both of dCache's layouts (`YYYY/MM/` folders or flat). `billing-error-*` files are not read.
- The read position per file is kept in `/var/lib/wlcg_converter/billing_positions.json`, saved atomically and only after the broker confirmed a batch. The first start begins at the end of the existing files and warns if there are none; after a stop or an outage the converter continues where it was, with a warning naming the number of days when it is more than one day behind.
- A file that got smaller is read again from the start; a file that vanished with unread lines is logged as a warning. Text-format billing files or a damaged read positions file stop the converter with exit code 2, read errors with exit code 1.

### Installation

- Once an hour the converter logs a status line: billing messages read, records converted, sent and skipped, the time of the last committed batch, and what it is doing now. `SIGUSR1` logs it at once, also while the converter waits for Kafka or the broker.
- The version is kept in one place, `wlcg.__version__`; `wlcgConverter.py --version` prints it and the converter logs it at startup, with the input and whether it sends.

- Python 3.10 or newer is required. `requirements.txt` pins stomp.py 9.0.0, PyYAML 6.0.3, python-dateutil 3.0.0 and kafka-python 3.0.11.
- The script imports the `wlcg` package next to it: install `wlcgConverter.py` and `wlcg/` together, as described in the README. The extensionless `wlcgConverter` is a symlink to `wlcgConverter.py`.
- The packages are installed into a virtual environment, `/opt/wlcgConverter/venv`; on EL9, whose `python3` is 3.9, it is created with `python3.12`. The systemd unit starts the converter with that environment's Python, and `/usr/bin/wlcgConverter` is no longer installed.
- The systemd unit runs the converter as the user `wlcgconverter` with `UMask=0077`, waits 30 seconds between restarts, does not restart after an invalid configuration (exit code 2), and has systemd create `/var/log/wlcg_converter` and `/var/lib/wlcg_converter`.
- The converter sets the umask 0077 itself, so the files it creates are private also where no systemd unit applies, e.g. on a Docker volume.
- The Docker image is based on `python:3.12-slim`, no longer installs `gcc`, and has a writable `/var/lib/wlcg_converter`; the k8s deployment mounts a volume there.
