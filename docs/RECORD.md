# wlcgConverter output record

This document describes the record wlcgConverter produces from a dCache billing record.

## When a record is produced

wlcgConverter reads dCache billing messages from Kafka. A message produces one record when it is a door request message (`msgType` is `request`) whose `moverInfo.protocolInfo.protocol` equals the configured `protocol` (default `Xrootd`). Successful and failed transfers both produce a record. All other messages, and messages that are not a JSON object, are skipped.

The record is a JSON object. It is sent to the AMQ topic `amq_topic` when `send_data` is `True`, and appended as one line to `path_to_converted_json_file` when `local_dump` is `True`. When `ip_filter_is_active` is `True`, records whose client address is in the configured IPv4 or IPv6 subnet are not sent to AMQ; they are still written to the local file. An IPv4-mapped IPv6 client address (`::ffff:a.b.c.d`) counts as IPv4, and a record whose client address cannot be read is not sent either.

Messages are read from Kafka in batches of up to 500. A batch counts as processed, and its Kafka offsets are committed, only after its records are written to the local file and the AMQ broker has confirmed them with a STOMP receipt. If the broker does not confirm a batch within 60 seconds, the connection is lost, or an output fails, the converter stops with exit code 1 without committing; at the next start it reads the same batch again. A record can therefore be sent more than once, but it is not lost.

## Fields

In the source column, `mi` stands for `moverInfo` and `pi` for `moverInfo.protocolInfo` of the billing message. String fields are never `null`. A numeric field is `null` when the billing message does not contain the value.

| Field | Type | Source | Value |
| --- | --- | --- | --- |
| `start_time` | integer | `date`, `mi.transferTime` | end of the transfer minus its duration, in milliseconds since the Unix epoch |
| `end_time` | integer | `date` | end of the transfer, in milliseconds since the Unix epoch |
| `operation` | string | `mi.isWrite` | `read`, `write` or `unknown` |
| `protocol` | string | `pi.protocol` | lowercase protocol name; `Xrootd` becomes `xroot`, `Http` becomes `https` |
| `protocol_version` | string | `pi.versionMajor`, `pi.versionMinor` | e.g. `5.0`; empty if not present |
| `server_technology` | string | config `server_technology` | default `dcache` |
| `server_site` | string | config `server_site` | |
| `server_version` | string | config `server_version` | |
| `storage_instance` | string | config `storage_instance` | default: config `instance` |
| `ipver` | string | `pi.host` | IP version of the client: `ipv4`, `ipv6` or `unknown` |
| `src_ip` | string | see Direction | IP address of the source |
| `dst_ip` | string | see Direction | IP address of the destination |
| `src_hostname` | string | | same as `src_ip` |
| `dst_hostname` | string | | same as `dst_ip` |
| `vo` | string | `subject` | see VO |
| `activity` | string | `pi.transferTag` | see SciTag |
| `auth_method` | string | `subject` | `x509`, `token`, `none` or `unknown`; see Authentication method |
| `file_path` | string | `transferPath`, else `mi.transferPath` | path of the file in the dCache namespace |
| `file_name` | string | `file_path` | see File name |
| `file_size` | integer | `fileSize` | size of the file in bytes |
| `transferred_volume` | integer | `mi.transferSize` | bytes transferred |
| `status_code` | integer | `status.code`, else `mi.status.code` | `0` on success, the dCache error code otherwise |
| `error_message` | string | `status.msg`, else `mi.status.msg` | the dCache error message; empty on success |
| `storage_internal_traffic` | boolean | `mi.isP2p` | `true` for pool-to-pool transfers |
| `src_site` | string | see Sites | site of the source |
| `dst_site` | string | see Sites | site of the destination |
| `traffic_scope` | string | see Sites | `LAN` or `UNKNOWN` |
| `remote_access` | boolean | see Sites | `false`; only present when `traffic_scope` is `LAN` |

## Rules

**Direction.** For a read, the pool (`mi.localEndpoint`) is the source and the client (`pi.host`) the destination. For a write, the client is the source and the pool the destination. For any other `mi.isWrite` value, `src_*` and `dst_*` are empty strings.

**IP addresses.** Addresses are written in the canonical form of RFC 5952, e.g. `2001:638:700:10a0::1:479`. An IPv4-mapped IPv6 address (`::ffff:a.b.c.d`) is written as the IPv4 address. The port is removed from the pool endpoint. A value that is not an IP address is passed through unchanged, and `ipver` is then `unknown`.

**Sites.** The pool end has the site `server_site`. The client end has the site `server_site` when the client address is in one of the networks in `local_networks`, and the client IP address otherwise. `traffic_scope` is `LAN`, with `remote_access` `false`, when the client address is in `local_networks`, and `UNKNOWN` otherwise.

**File name.** `file_name` is `file_path` with the longest matching prefix from `file_name_strip_prefixes` removed, keeping the leading `/`: with the prefix `/pnfs/desy.de/cms/tier2`, `/pnfs/desy.de/cms/tier2/store/data/x.root` becomes `/store/data/x.root`. Prefixes match whole path components only, so `/a/b` does not match `/a/bc/x.root`. When no prefix matches, or none is configured, `file_name` is `file_path`.

**Sizes and times.** `file_size` and `transferred_volume` are sent as dCache bills them; `transferred_volume` can be larger than `file_size` (about 0.1-0.5 % of the records). Durations are not capped: a transfer can run for days, and `start_time` is then that much earlier than `end_time`.

**Status.** `status_code` and `error_message` come from the door's `status`, the final result of the request. When it has no code, the pool's `mi.status` is used. `error_message` is sent whole, however long.

**VO.** The VO comes from the VOMS FQANs in the billing `subject`: the VO of the primary FQAN (`FQANPrincipal[/cms,primary]` → `cms`), else of the first FQAN, in lowercase. Groups and roles are not included. Without an FQAN, `vo` is the experiment of the SciTag (see SciTag), except the registry's generic `default` experiment. Otherwise `vo` is `unknown`.

**SciTag.** `pi.transferTag` holds the `scitag.flow` value the client sent with the transfer. A valid value is an integer from 64 to 65535 that encodes an experiment id and an activity id as `experiment << 6 | activity`; for example `206` is experiment 3, activity 14. The ids are looked up in the SciTags registry (scitags.org), where `206` is `cms` / `Analysis Input`. `activity` is the activity name. It is `unknown` when the tag is empty, not a valid value, or not in the registry.

The registry is loaded once, when the converter starts: from `scitags_url`, else from `scitags_cache_file`, else from the copy included with the converter (`wlcg/scitags_bundled.json`). After a successful download the converter writes it to `scitags_cache_file`. Only `https` URLs are used, and a download is rejected if it is larger than 1 MB or not in the registry's format.

**Authentication method.** From the principals in the billing `subject`:

| Subject contains | `auth_method` |
| --- | --- |
| `OidcSubjectPrincipal`, `JwtJtiPrincipal`, `JwtSubPrincipal`, `OpenIdGroupPrincipal`, `OpenIdClientPrincipal` or `OAuthProviderPrincipal` | `token` |
| otherwise, a DN or an `FQANPrincipal` | `x509` |
| only `Origin` entries, or nothing | `none` |
| anything else, or no `subject` | `unknown` |

dCache's own macaroons (`MacaroonPrincipal`) count as `unknown`; they are seen with Https only.

## Configuration

These settings in `wlcgConverter_config.yaml` determine the record's values:

| Setting | Required | Effect |
| --- | --- | --- |
| `protocol` | no, default `Xrootd` | which transfers produce a record |
| `server_site` | yes | `server_site`, and the site of the pool end |
| `server_version` | yes | `server_version` |
| `server_technology` | no, default `dcache` | `server_technology` |
| `storage_instance` | no, default `instance` | `storage_instance` |
| `local_networks` | no | list of CIDR networks; see Sites |
| `file_name_strip_prefixes` | no | list of absolute path prefixes; see File name |
| `scitags_url` | no, default `https://scitags.org/api.json` | where the SciTags registry is downloaded from; must be `https` |
| `scitags_cache_file` | no | file the downloaded registry is saved to and read from when the download fails; its directory must be writable |

Values that YAML reads as numbers, such as a version `10.10`, must be quoted. The converter checks these settings at startup and exits with code 2 if one is missing or invalid.
