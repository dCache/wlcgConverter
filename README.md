# wlcgConverter

wlcgConverter turns dCache billing records into WLCG transfer-monitoring records and sends them to CERN's MONIT message broker. It reads the billing records either from Kafka or from dCache's JSON billing files, converts each xroot transfer into one record, and sends the records over verified TLS. Optionally it also writes them to a local file.

The current release is in [CHANGELOG.md](CHANGELOG.md). `wlcgConverter.py --version` prints the version of an installed converter, and the converter logs it at startup.

Contents: [What is sent](#what-is-sent) · [Requirements](#requirements) · [Choosing the input](#choosing-the-input) · [Installation with systemd](#installation-with-systemd) · [Docker and Kubernetes](#docker-and-kubernetes) · [Configuration](#configuration) · [Reading billing files](#reading-billing-files) · [Operation](#operation) · [Security](#security) · [Contributing](#contributing)

## What is sent

One record per xroot transfer: a read or a write between a client and a dCache pool, successful or failed. [docs/RECORD.md](docs/RECORD.md) describes every field and where it comes from. A record looks like this (example values):

```json
{"start_time": 1789396257112, "end_time": 1789396298362, "operation": "read", "protocol": "xroot",
 "protocol_version": "5.0", "server_technology": "dcache", "server_site": "EXAMPLE-SITE",
 "server_version": "11.2.11", "storage_instance": "main", "ipver": "ipv4",
 "src_hostname": "192.0.2.10", "src_ip": "192.0.2.10", "dst_hostname": "198.51.100.7", "dst_ip": "198.51.100.7",
 "vo": "cms", "activity": "Analysis Input", "auth_method": "x509",
 "file_path": "/data/example/store/mc/file.root", "file_name": "/store/mc/file.root",
 "file_size": 2147483648, "transferred_volume": 2147483648, "status_code": 0, "error_message": "",
 "storage_internal_traffic": false, "src_site": "EXAMPLE-SITE", "dst_site": "198.51.100.7", "traffic_scope": "UNKNOWN"}
```

Not sent:
- the user's DN, e-mail or FQAN groups and roles; only the bare VO name is sent;
- transfers of clients in the subnets of the IP filter, if it is on (see [Configuration](#configuration));
- requests that dCache rejects before a transfer starts, such as "file not found": their billing record has no transfer part.

## Requirements

- **Linux** with **Python 3.10 or newer** (tested with 3.10, 3.12 and 3.14), or Docker/Kubernetes.
- **dCache** writing its billing records to one of the inputs:
  - **Kafka:** dCache 9.2 or newer with billing records sent to Kafka; see the [dCache book on Kafka](https://www.dcache.org/documentation/Book-9.2/kafkaproducer.shtml). The converter needs network access to the Kafka brokers.
  - **Billing files:** dCache 10.0 or newer with `billing.format.json=true`. The converter runs on the host where dCache's billing service writes the files.
- **To send to CERN:** a host certificate and key whose DN CERN has whitelisted (ask [wlcgmon-tf@cern.ch](mailto:wlcgmon-tf@cern.ch)), the CA certificates that signed the broker's certificate in one PEM file, and the topic agreed with CERN.

Run one converter per dCache instance. With billing files, run at most one converter per host: its read positions are kept in a fixed file (see [Reading billing files](#reading-billing-files)).

## Choosing the input

| | Kafka (`input: kafka`, the default) | Billing files (`input: file`) |
| --- | --- | --- |
| Use it when | the site already sends billing records to Kafka | the site has no Kafka |
| Runs on | any host that reaches the Kafka brokers | the host with dCache's billing directory |
| After an outage | continues from its committed position, as long as Kafka still holds the records (the topic's retention) | continues from its read positions, as long as the billing files are still there |
| First start | begins at the end of the topic | begins at the end of the billing files |

Use one input per dCache instance, never both: every record would be sent twice.

## Installation with systemd

Run these commands as root, from the repository root.

**1. Python and the packages.** The packages, with the exact versions in `requirements.txt`, go into their own virtual environment, so they do not depend on or change the system's Python packages. On EL9 (RHEL, AlmaLinux, Rocky) the default `python3` is 3.9, which is too old, so install `python3.12`; on other distributions use any Python 3.10 or newer.
```
dnf install python3.12
mkdir -p /opt/wlcgConverter
python3.12 -m venv /opt/wlcgConverter/venv
/opt/wlcgConverter/venv/bin/pip install -r requirements.txt
```

**2. The converter, the unit and the configuration.** The script and the `wlcg` package must stay together in one directory.
```
cd wlcgConverterPackage
cp -r wlcgConverter.py wlcg /opt/wlcgConverter/
cp wlcgConverter.service /etc/systemd/system/
mkdir -p /etc/wlcg_converter
cp wlcgConverter_config.yaml /etc/wlcg_converter/
```

**3. The service user and its directories.** The converter runs as the user `wlcgconverter`, not as root. The configuration and the certificate files may hold secrets: make them readable by that user's group only. The log directory and the state directory (read positions, SciTag cache) belong to the user and are readable by it only; systemd keeps them so at every start, and creating them now lets you run the converter by hand before the first start.
```
useradd -r -s /sbin/nologin wlcgconverter
chown root:wlcgconverter /etc/wlcg_converter/wlcgConverter_config.yaml
chmod 640 /etc/wlcg_converter/wlcgConverter_config.yaml
install -d -o wlcgconverter -g wlcgconverter -m 700 /var/log/wlcg_converter /var/lib/wlcg_converter
```
Give the certificate, key and CA files the same owner, group and mode as the configuration. With billing files, also give the user read access to the billing directory (see [Reading billing files](#reading-billing-files)).

**4. Configure** `/etc/wlcg_converter/wlcgConverter_config.yaml` (see [Configuration](#configuration)), then check it by running the converter by hand as the service user, with the same command as the unit. Stop it with Ctrl-C.
```
sudo -u wlcgconverter /opt/wlcgConverter/venv/bin/python /opt/wlcgConverter/wlcgConverter.py /etc/wlcg_converter/wlcgConverter_config.yaml
```
A missing or invalid setting stops it at once with exit code 2 and a message naming the setting.

**5. Start the service** and let it start at boot:
```
systemctl daemon-reload
systemctl enable --now wlcgConverter.service
systemctl status wlcgConverter.service
```

To update the converter, copy the new `wlcgConverter.py` and `wlcg/` over the old ones, update the packages from the new `requirements.txt`, and restart the service. [CHANGELOG.md](CHANGELOG.md) lists the settings each release adds.

## Docker and Kubernetes

The `Dockerfile` builds an image that runs the converter as the unprivileged user `wlcgconverter`:
```
docker build -t wlcgconverter .
docker run -d --restart unless-stopped --name wlcgconverter \
  -v /etc/wlcg_converter:/etc/wlcg_converter:ro \
  -v wlcg-state:/var/lib/wlcg_converter \
  wlcgconverter
```
- The configuration is read from `/etc/wlcg_converter/wlcgConverter_config.yaml` in the container; the certificate paths in it must be paths inside the container.
- Keep `/var/lib/wlcg_converter` on a volume, so the read positions and the SciTag cache survive a new container.
- With billing files, also mount the billing directory read-only, e.g. `-v /var/lib/dcache/billing:/var/lib/dcache/billing:ro`. The container's user must be able to read it.
- Start the container with a restart policy: after a failed delivery the converter stops with exit code 1 and must be started again to resend.

For Kubernetes, `k8s/deployment.yaml` and [k8s/README.md](k8s/README.md) give a starting point for the Kafka input. Its `emptyDir` for `/var/lib/wlcg_converter` is lost when the pod is replaced; with billing files, use a persistent volume instead, or the converter starts again at the end of the files.

CERN builds an image from this repository (`registry.cern.ch/wlcg-ops/wlcg-converter`, used in `k8s/deployment.yaml`). Check with CERN which release it holds, or build your own from the release you want.

## Configuration

All settings are in `wlcgConverter_config.yaml`; the comments in the example file explain each one. Leave a setting empty to use its default. Values that YAML reads as numbers, such as a version `10.10`, must be quoted. The converter checks the configuration at startup and stops with exit code 2, naming the setting, if one is missing or invalid.

**Input**

| Setting | Required | Meaning |
| --- | --- | --- |
| `input` | no, default `kafka` | `kafka` or `file` |
| `kafka_broker_incoming` | with `input: kafka` | list of Kafka brokers, `host:port` |
| `topic` | with `input: kafka` | the Kafka topic with the billing records |
| `billing_dir` | with `input: file` | dCache's `billing.text.dir`, e.g. `/var/lib/dcache/billing` |
| `instance` | yes | name of the dCache instance; names the Kafka consumer group (`wlcgConverter-<instance>-consumer`) and is the default of `storage_instance` |
| `protocol` | no, default `Xrootd` | billing records of other protocols are skipped |

**The site, for the record** (see [docs/RECORD.md](docs/RECORD.md))

| Setting | Required | Meaning |
| --- | --- | --- |
| `server_site` | yes | the WLCG site name of this storage |
| `server_version` | yes | the dCache release, quoted, e.g. `"11.2.11"` |
| `server_technology` | no, default `dcache` | |
| `storage_instance` | no, default `instance` | |
| `local_networks` | no | list of CIDRs of the site's own networks; their clients count as `LAN` |
| `file_name_strip_prefixes` | no | list of path prefixes removed from `file_path` to build `file_name` |
| `scitags_url` | no, default `https://scitags.org/api.json` | where the SciTags registry is downloaded from at startup; https only |
| `scitags_cache_file` | no | where the downloaded registry is saved and read from when the download fails, e.g. `/var/lib/wlcg_converter/scitags.json` |

**Sending to CERN**

| Setting | Required | Meaning |
| --- | --- | --- |
| `send_data` | no, default `False` | `True` sends the records to the broker |
| `amq_host` | with `send_data` | the broker's host name; its certificate must be issued for this name |
| `amq_port_tls` | with `send_data` | the broker's TLS port, 1-65535 |
| `amq_topic` | with `send_data` | the topic agreed with CERN |
| `amq_ca_certs` | with `send_data` | PEM file with the CA certificates that signed the broker's certificate |
| `path_to_cert`, `path_to_key` | with `send_data`, or `username` and `password` | host certificate and key for the login |
| `username`, `password` | with `send_data`, if no certificate is set | login with a password, also over TLS only |
| `amq_port` | no | not used; records are sent to `amq_port_tls` only |

**Optional outputs, filter and logging**

| Setting | Required | Meaning |
| --- | --- | --- |
| `ip_filter_is_active` | no, default `False` | `True`: records of clients in the subnets below are not sent to the broker (they are still written to the local file) |
| `ipv4_network_address`, `ipv4_cidr` | with the IP filter, this pair or the IPv6 pair or both | an IPv4 subnet, e.g. `'192.0.2.0'` and `'24'` |
| `ipv6_network_address`, `ipv6_cidr` | | an IPv6 subnet, e.g. `'2001:db8::'` and `'32'` |
| `local_dump` | no, default `False` | `True` also appends every record to a local file |
| `path_to_converted_json_file` | with `local_dump` | that file, in a directory the service user can write |
| `verbose` | no, default `False` | `True` sets the converter's log level to DEBUG; the handlers in `config::logging` must be at DEBUG too to show it |
| `config::logging` | yes | Python logging configuration; the example writes to the console (the journal) and to `/var/log/wlcg_converter/wlcg_converter.log` |

## Reading billing files

**dCache:** set `billing.format.json=true` for the billing service (`billing.enable.text=true`, the default, must stay on). dCache then writes one JSON record per line to `<billing.text.dir>/YYYY/MM/billing-YYYY.MM.DD`, or to `<billing.text.dir>/billing-YYYY.MM.DD` with `billing.text.flat-dir=true`; both layouts are read. `billing-error-*` files hold copies of the failed records and are not read. Files in dCache's text format cannot be read: the converter stops with exit code 2 and says so.

**Configuration:** `input: file` and `billing_dir`. `kafka_broker_incoming` and `topic` are not needed then.

**Permissions:** the user `wlcgconverter` needs read access to `billing_dir`, including the month folders dCache creates later. One way is an ACL with a default entry, run as root:
```
setfacl -R -m u:wlcgconverter:rX /var/lib/dcache/billing
find /var/lib/dcache/billing -type d -exec setfacl -d -m u:wlcgconverter:rX {} +
sudo -u wlcgconverter ls /var/lib/dcache/billing
```
The converter only reads there; it never writes, moves or deletes billing files.

**Read positions:** the converter keeps, per file, how far it has read, in `/var/lib/wlcg_converter/billing_positions.json`, and saves it only after the broker confirmed a batch. At the first start it begins at the current end of the files, so nothing old is sent. After a stop or an outage it continues where it was. Records are lost only if a file is deleted or compressed before it was read; the converter logs a warning then. Keep the billing files uncompressed for at least a few days.

After a long stop, everything written since then is read and sent in one go; at startup the converter logs a warning with the number of days. To skip that and start at the end of the files instead, delete `/var/lib/wlcg_converter/billing_positions.json` before starting it.

Two deliberate choices, which can be changed if sites need it:
- the read positions file has a fixed path, the systemd unit's state directory, and no setting; so at most one converter with billing files runs on a host;
- a fully read file is no longer watched once it is 3 days older (by name) than the newest file; late lines in it after that are not read.

**Switching from Kafka:** stop the service, set `input: file` and `billing_dir`, start it again. It begins at the end of the files, so records written while it was stopped are not sent.

## Operation

**Delivery.** Records are read and sent in batches of up to 500 billing messages. A batch is marked as done (committed in Kafka, or saved in the read positions) only after the broker has confirmed it. If the broker does not confirm a batch, the converter logs the reason and stops with exit code 1; at the next start it reads and sends that batch again. A record can therefore arrive twice, but it is not lost.

**Exit codes and restarts.**

| Exit code | Meaning | systemd |
| --- | --- | --- |
| 0 | stopped by `systemctl stop` or Ctrl-C, after finishing the batch in progress | - |
| 1 | Kafka, the billing files or the broker failed; a restart may help | restarts it after 30 seconds |
| 2 | invalid configuration, or billing files that are not JSON; a restart cannot help | does not restart; fix the cause and start it again |

`systemctl stop` lets the converter finish the batch in progress before it exits; a second stop signal ends it at once, and that batch is sent again at the next start.

**Logs and status.** The converter logs to the journal and to `/var/log/wlcg_converter/wlcg_converter.log`:
```
journalctl -u wlcgConverter.service
```
At startup it logs its version, the input and whether it sends. Once an hour it logs a status line: how many billing messages it read, how many records it converted, sent and skipped, when it last committed a batch, and what it is doing now. To get that line at once, e.g. when you suspect it is stuck, send it the signal `SIGUSR1`; it answers even while it waits for Kafka or the broker:
```
systemctl kill -s USR1 wlcgConverter.service      # systemd
docker kill --signal USR1 <container>             # Docker
kubectl exec <pod> -- kill -USR1 1                # Kubernetes
```

systemd restarts the converter without a message of its own. While the broker cannot be reached, the converter stops and is restarted every 30 seconds, with an error each time. When Kafka cannot be reached between batches, the converter keeps running: kafka-python logs a few errors (loggers `kafka.*`) every 10 seconds or so, and the converter continues once Kafka is back. To see how often the converter was restarted:
```
systemctl show -p NRestarts wlcgConverter.service
```

## Security

- Records and the login go to the broker over TLS only, and the broker's certificate and host name are verified against `amq_ca_certs`.
- The converter runs as an unprivileged user; the files it creates are readable by that user only.
- The converter connects to Kafka without TLS or a login. The billing records carry user DNs, so run it only where the connection to Kafka stays inside the site's trusted network.

Please report security problems privately, as described in [SECURITY.md](SECURITY.md), not in a public issue.

## Contributing

Issues and pull requests are welcome on [GitHub](https://github.com/dCache/wlcgConverter/issues); see [CONTRIBUTING.md](CONTRIBUTING.md) for how to run the tests.

## License

Apache License 2.0; see [the license text](https://www.apache.org/licenses/LICENSE-2.0).
