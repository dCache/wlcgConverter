# Trial run

Run the v2 converter against the production Kafka billing topic **without sending anything to CERN**, then analyse what it wrote. It only reads from Kafka, and dCache is not touched.

To try dCache's billing files as input instead, see [File input trial under systemd](#file-input-trial-under-systemd).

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

## File input trial under systemd

The converter reads dCache's JSON billing files instead of Kafka (`input: file`). Run it next to the Kafka trial on the same node: both see the same transfers, so comparing their outputs hour by hour tests the file input against Kafka. It also works alone, without the comparison. Nothing is sent to CERN.

### 1. Check first

- dCache writes JSON billing files: `billing.format.json = true` for the billing cell (dCache 10.0 or newer). The directory is `billing.text.dir`. With the text format the converter stops at once (exit code 2).
- The node can read that directory, on the billing host or through a read-only mount. The files are named `billing-YYYY.MM.DD`, in `YYYY/MM/` folders or all in one folder. Check as the service user:

```bash
sudo -u wlcgconverter ls -lR <billing dir> | tail
sudo -u wlcgconverter head -c 300 <billing dir>/<YYYY>/<MM>/billing-<YYYY.MM.DD>; echo   # must start with {
```

### 2. Install or update the code, as root

From an up-to-date clone of the `trial-run` branch (`git pull`). On a node without the Kafka trial, first install as in step 2 of the Kafka trial above, without its config. Then:

```bash
cp -r wlcgConverterPackage/wlcgConverter.py wlcgConverterPackage/wlcg /opt/wlcgConverter/
cp trial/compare_outputs.py trial/analyze_output.py /opt/wlcgConverter/
/opt/wlcgConverter/venv/bin/python /opt/wlcgConverter/wlcgConverter.py --version   # wlcgConverter 2.0.0
systemctl restart wlcgConverter.service        # if the Kafka trial runs: it continues on the new code
```

Second unit and config for the file input:

```bash
sed 's|wlcgConverter_config.yaml|wlcgConverter_file_config.yaml|' wlcgConverterPackage/wlcgConverter.service \
    > /etc/systemd/system/wlcgConverter-file.service
cp trial/systemd/trial-config-file.yaml /etc/wlcg_converter/wlcgConverter_file_config.yaml
chown root:wlcgconverter /etc/wlcg_converter/wlcgConverter_file_config.yaml
chmod 640 /etc/wlcg_converter/wlcgConverter_file_config.yaml
cp trial/systemd/wlcg-trial-output.logrotate /etc/logrotate.d/wlcg-trial-output   # rotates both outputs
```

Fill in every `FILL IN` in `/etc/wlcg_converter/wlcgConverter_file_config.yaml`. For the comparison, `server_site`, `server_version`, `storage_instance`, `local_networks` and `file_name_strip_prefixes` must be the same as in the Kafka trial's config.

### 3. Start

```bash
systemctl daemon-reload
systemctl enable --now wlcgConverter-file.service
journalctl -u wlcgConverter-file.service -n 20
```

At the first start it logs `No /var/lib/wlcg_converter/billing_positions.json yet: starting at the end of the billing files`: records already in the files are not read, only new ones. A warning `No billing files named billing-YYYY.MM.DD …` means `billing_dir` is wrong, or dCache has not written a file yet. A wrong setting stops it with exit code 2 and the journal names the setting.

### 4. Watch, now and then

```bash
journalctl -u wlcgConverter-file.service --since today | grep -E "WARNING|ERROR"   # gone or shrunk files, stops
systemctl kill -s USR1 wlcgConverter-file.service; journalctl -u wlcgConverter-file.service -n 1   # status now
systemctl show -p NRestarts wlcgConverter-file.service
ls -lh /var/lib/wlcg_converter/
```

Once an hour each converter logs a status line: messages read, records converted, the last committed batch and what it is doing. Things to try during the trial, one at a time, and to check in the comparison afterwards:

- `systemctl stop`, wait a few minutes, `systemctl start`: it continues where it stopped, nothing missing.
- `systemctl kill -s KILL wlcgConverter-file.service` (systemd restarts it after 30 s): nothing missing; up to one batch can be written twice.
- The day change at local midnight: a `New billing file …` line, and no gap in the comparison.

Unlike Kafka, the billing files keep everything: an outage loses nothing as long as the files stay. After a stop of more than a day it warns how many days it is behind and catches up.

### 5. Compare with the Kafka trial

The outputs rotate daily. Give the same days of both to the compare script, e.g. from `/var/lib/wlcg_converter`:

```bash
cd /var/lib/wlcg_converter
python3 /opt/wlcgConverter/compare_outputs.py --kafka trial-output.json-20261215 --files file-output.json-20261215 \
    > /root/compare-20261215.md
```

Compressed days (`.gz`) can be given as they are, and several days per side. Only full hours that both outputs cover are compared, by the records' `end_time` (UTC), so the first and last hour of a file are left out. The report has, per hour, the records of each side, how many match exactly, and how many are only on one side; for records that differ, the names of the fields that differ. It holds counts and field names only and can be shared. `--examples` also prints a few of the unmatched records: keep that version local. It needs about 200 MB of RAM and 10 seconds for a million records on each side (measured with synthetic records).

What to expect: every hour matches, apart from a few records written twice after a kill (counted under "more than once"). `analyze_output.py` works on `file-output.json` as on the Kafka output.

### 6. Stop and clean up

```bash
systemctl disable --now wlcgConverter-file.service
rm /etc/systemd/system/wlcgConverter-file.service /etc/wlcg_converter/wlcgConverter_file_config.yaml
systemctl daemon-reload
rm /var/lib/wlcg_converter/file-output.json* /var/lib/wlcg_converter/billing_positions.json
```

For production with file input, the config goes to `/etc/wlcg_converter/wlcgConverter_config.yaml` and the normal unit `wlcgConverter.service` is used (see the repository's README). Keep `billing_positions.json` if the production converter should continue where the trial stopped; delete it to start at the end of the files.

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
