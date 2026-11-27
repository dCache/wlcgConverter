# Trial run

Run the v2 converter against the production Kafka billing topic **without sending anything to CERN**, then analyse what it wrote. It only reads from Kafka, and dCache is not touched.

You need:

- a Linux host that can reach the dCache billing Kafka brokers
- the brokers' addresses and the billing topic name
- the `python3.12` package (on EL9; any Python 3.10 or newer works)
- a clone of this repository's `trial-run` branch: the converter plus this `trial/` directory
- about 1 GB of disk for a day (about 1 KB per transfer)

No root is needed except to install `python3.12`, no systemd, and no certificates. `pip` downloads the four pinned packages from PyPI.

## 1. Install, as a normal user

```bash
git clone -b trial-run <repository URL> ~/wlcgConverter
mkdir ~/wlcg-trial && cd ~/wlcg-trial
python3.12 -m venv venv
venv/bin/pip install -r ~/wlcgConverter/requirements.txt
cp -r ~/wlcgConverter/wlcgConverterPackage/wlcgConverter.py ~/wlcgConverter/wlcgConverterPackage/wlcg .
cp ~/wlcgConverter/trial/trial-config.yaml ~/wlcgConverter/trial/analyze_output.py .
```

The run happens in `~/wlcg-trial`, so its output never lands in the clone.

## 2. Configure

Edit `trial-config.yaml` and fill in every `FILL IN`:

- the Kafka brokers and topic
- `server_version`
- `storage_instance`
- `local_networks`

To check the config without starting the run, start the converter (step 3) and stop it with `Ctrl-C` after `Connection to Kafka established.`. A wrong setting stops it at once with a message naming the setting (exit code 2).

## 3. Run, in the foreground, for about a day

In `tmux` or `screen`, from `~/wlcg-trial`:

```bash
timeout 24h venv/bin/python wlcgConverter.py trial-config.yaml
```

It starts with records that arrive after it started. You can watch it in a second terminal:

```bash
tail -f trial.log             # warnings and errors
tail -f trial-output.json     # converted records, one JSON object per line
```

`Ctrl-C` stops it early. If it stops by itself, `trial.log` says why. With `send_data: False`, that happens only if Kafka is unreachable at startup or the output file cannot be written.

## 4. Analyse

```bash
python3 analyze_output.py trial-output.json > trial-report.md
```

By default the report masks every example (letters become `x`, digits become `9`), so it can be shared. Add `--examples` to see the real values; keep that version local.

| Report section | Question it answers |
| --- | --- |
| Fields and types | Does every record have the 28 fields (27 when `traffic_scope` is `UNKNOWN`) with the right types? |
| Value distributions | Are `vo`, `activity`, `auth_method` and `traffic_scope` plausible? How often is something `unknown`? |
| Consistency checks | Are times, sizes, IPs, sites and status consistent? Does `fileSize` look right on uploads? |
| Privacy scan | Are there DNs, emails, user areas in paths, host names or IPs in fields where they don't belong? A host name in `file_path` such as `desy.de` in `/pnfs/desy.de/...` is expected. |
| Error messages | What do real dCache error messages contain: paths, pool names, identities? |

Also compare a few records with Kibana by hand. Find the same transfer by `file_path` and `end_time`, and check direction, sizes, status and the client IP.

## 5. Clean up

`trial-output.json` and `trial.log` contain real IPs and paths. Delete them, or the whole `~/wlcg-trial` directory, when done. The Kafka consumer group can be removed with Kafka's tools:

```bash
kafka-consumer-groups.sh --bootstrap-server <broker> --delete --group wlcgConverter-trial-consumer
```

## Longer trial on a node, under systemd

The same trial, for weeks instead of a day: installed as in production (see the repository's README), with the unit `wlcgConverterPackage/wlcgConverter.service` unchanged. Only the config differs, plus a daily rotation of the output file. Nothing is sent to CERN.

You need root on the node, and disk for the output: about 1–2 GB per day before compression. The rotation keeps 60 days, compressed after the second day.

### 1. Check the node first

Each broker by IPv6 and by IPv4. kafka-python does not fall back to IPv4 when IPv6 times out:

```bash
for b in <broker1> <broker2> <broker3>; do nc -6 -vz -w 5 $b 9092; nc -4 -vz -w 5 $b 9092; done
df -h /var/lib
```

If IPv6 times out and IPv4 connects, add IPv4-only lines to `/etc/hosts` for each broker, under its full and its short name (the short name is what the brokers hand out):

```text
131.169.191.149  it-kafka-broker04.desy.de  it-kafka-broker04
```

### 2. Install, as root

From a clone of the `trial-run` branch:

```bash
dnf install python3.12
mkdir -p /opt/wlcgConverter
python3.12 -m venv /opt/wlcgConverter/venv
/opt/wlcgConverter/venv/bin/pip install -r requirements.txt
cp -r wlcgConverterPackage/wlcgConverter.py wlcgConverterPackage/wlcg /opt/wlcgConverter/
cp wlcgConverterPackage/wlcgConverter.service /etc/systemd/system/
useradd -r -s /sbin/nologin wlcgconverter
mkdir -p /etc/wlcg_converter
cp trial/systemd/trial-config.yaml /etc/wlcg_converter/wlcgConverter_config.yaml
chown root:wlcgconverter /etc/wlcg_converter/wlcgConverter_config.yaml
chmod 640 /etc/wlcg_converter/wlcgConverter_config.yaml
cp trial/systemd/wlcg-trial-output.logrotate /etc/logrotate.d/wlcg-trial-output
cp trial/analyze_output.py /opt/wlcgConverter/
```

Then fill in every `FILL IN` in `/etc/wlcg_converter/wlcgConverter_config.yaml`, as for the short trial.

### 3. Start

```bash
systemctl daemon-reload
systemctl enable --now wlcgConverter.service
systemctl status wlcgConverter.service
```

`active (running)` and, in the log, `Connection to Kafka established.` mean it works. `enable` also starts it after a reboot. A wrong setting stops it with exit code 2, and systemd does not restart it; the journal names the setting. Fix the config, then `systemctl restart wlcgConverter.service`.

### 4. Watch, now and then

```bash
journalctl -u wlcgConverter.service -f                        # the log
journalctl -u wlcgConverter.service --since today | grep -E "ERROR\] - (Stopped|Could not)"   # stops today
journalctl -u wlcgConverter.service --since today | grep -c "\[kafka.*\[ERROR\]"              # Kafka errors today
systemctl show -p NRestarts wlcgConverter.service             # restarts since the start
ls -lh /var/lib/wlcg_converter/                               # output files and their size
```

After a stop (exit code 1, e.g. Kafka unreachable at startup or a failed commit), systemd starts it again after 30 seconds, and it continues where it stopped. If Kafka goes away between batches, the converter does not stop: kafka-python keeps reconnecting and logs a few `[kafka...] - [ERROR]` lines every 10 seconds, and the converter carries on once Kafka is back. Such an outage shows only in the Kafka error count, not in `NRestarts`. The billing topic only keeps a few hours of messages, so **an outage longer than that loses records**. Check the stops, the Kafka errors and `NRestarts` at least daily.

### 5. Analyse

The output files in `/var/lib/wlcg_converter/`, readable by root only:

| File | Contents |
|---|---|
| `trial-output.json` | today, still being written |
| `trial-output.json-YYYYMMDD` | the day before |
| `trial-output.json-YYYYMMDD.gz` | older days, compressed |

One day's report:

```bash
cd /var/lib/wlcg_converter
zcat trial-output.json-20261120.gz | python3 /opt/wlcgConverter/analyze_output.py /dev/stdin > /root/trial-report-20261120.md
```

For the uncompressed file of the day before, use `python3 /opt/wlcgConverter/analyze_output.py trial-output.json-YYYYMMDD` instead. The script reads line by line, so a whole day needs well under 1 GB of RAM. As before, the report masks examples and can be shared.

### 6. Stop and clean up

```bash
systemctl disable --now wlcgConverter.service
rm /etc/logrotate.d/wlcg-trial-output
rm -r /var/lib/wlcg_converter        # the output: real IPs, and user names in paths
```

The consumer group `wlcgConverter-trial-consumer` expires by itself after Kafka's offset retention (7 days by default). For production, keep the installation, put the real config in place, and remove only the rotation file and the trial output.

### Without root

A systemd user service works too, but is less like production. Changes:
- Copy the unit to `~/.config/systemd/user/`, remove the `User=`, `Group=`, `LogsDirectory*` and `StateDirectory*` lines, and point `ExecStart` and the config's paths at your home directory.
- Start it with `systemctl --user enable --now wlcgConverter.service`.
- `loginctl enable-linger <user>` is needed, so it keeps running after you log out; that can need an admin once.
- Without the rotation file, run logrotate from your own crontab instead.

## Later, before sending to CERN: certificate check

This is not part of the trial run. It needs, on the host that will send:

- a host certificate and key whose DN CERN has whitelisted (request via wlcgmon-tf@cern.ch)
- a PEM file with the CERN Grid CA and CERN Root CA 2 certificates (`amq_ca_certs`)

With those files in place, this command opens a TLS connection to the broker and sends no data:

```bash
openssl s_client -connect dashb-lb-mb.cern.ch:61123 \
    -CAfile <CA file> -cert <host certificate> -key <host key> \
    -verify_hostname dashb-lb-mb.cern.ch -verify_return_error </dev/null
```

`Verify return code: 0 (ok)` means the broker's certificate and name check out, and the broker accepted the host certificate. Whether the certificate may *publish* shows at the first real start: the converter logs in before it reads anything, and stops with an error if the login is refused.
