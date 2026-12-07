import logging
import os
import sys

import pytest
import yaml

import wlcgConverter
from wlcg.config import Config, ConfigError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLE_CONFIG = os.path.join(ROOT, 'wlcgConverterPackage', 'wlcgConverter_config.yaml')

KAFKA = {"kafka_broker_incoming": ["localhost:9092"], "topic": "billing-cms", "instance": "cms"}
MINIMAL = dict(KAFKA, server_site="DESY-HH", server_version="10.2.5")


def make(**overrides):
    raw = dict(MINIMAL)
    raw.update(overrides)
    return Config(raw)


def test_defaults():
    conf = make()
    assert conf.server_technology == "dcache"
    assert conf.server_site == "DESY-HH"
    assert conf.server_version == "10.2.5"
    assert conf.storage_instance == "cms"
    assert conf.local_networks == []
    assert conf.strip_prefixes == []


def test_v1_keys_still_work_and_empty_values_are_dropped():
    conf = make(amq_topic="/topic/xrootd.dcache", amq_port_tls=None)
    assert conf["amq_topic"] == "/topic/xrootd.dcache"
    assert conf.get("instance") == "cms"
    assert "amq_port_tls" not in conf


def test_explicit_values_are_stripped():
    conf = make(server_technology="dcache ", server_site=" DESY-ZN ", storage_instance="cms-t2")
    assert (conf.server_technology, conf.server_site, conf.storage_instance) == ("dcache", "DESY-ZN", "cms-t2")


@pytest.mark.parametrize("key", ["server_technology", "storage_instance"])
def test_blank_optional_string_falls_back_to_default(key):
    conf = make(**{key: "  "})
    assert (conf.server_technology, conf.storage_instance) == ("dcache", "cms")


@pytest.mark.parametrize("key", ["server_site", "server_version"])
@pytest.mark.parametrize("value", [None, "", "  "])
def test_obligatory_keys(key, value):
    with pytest.raises(ConfigError, match=key):
        make(**{key: value})


def test_v1_switches_default_to_off():
    raw = dict(MINIMAL, local_dump=None, send_data=None, verbose=None, ip_filter_is_active=None)
    conf = Config(raw)
    assert [conf[k] for k in ("local_dump", "send_data", "verbose", "ip_filter_is_active")] == [False] * 4
    assert conf["protocol"] == "Xrootd"


@pytest.mark.parametrize("value, expected", [(" Xrootd ", "Xrootd"), ("  ", "Xrootd"), ("Http", "Http")])
def test_protocol_is_cleaned(value, expected):
    assert make(protocol=value)["protocol"] == expected


@pytest.mark.parametrize("key", ["local_dump", "send_data", "verbose", "ip_filter_is_active"])
def test_v1_switch_must_be_boolean(key):
    # a quoted "False" would be truthy
    with pytest.raises(ConfigError, match=key):
        make(**{key: "False"})


@pytest.mark.parametrize("key", ["kafka_broker_incoming", "topic", "instance"])
def test_kafka_keys_are_obligatory(key):
    with pytest.raises(ConfigError, match=key):
        make(**{key: None})


def test_local_dump_needs_a_path():
    with pytest.raises(ConfigError, match="path_to_converted_json_file"):
        make(local_dump=True)
    assert make(local_dump=True, path_to_converted_json_file="/tmp/out.json")["local_dump"] is True


# the AMQ settings send_data needs are tested in test_amq.py


def test_unquoted_version_is_rejected():
    # YAML reads an unquoted 10.10 as the float 10.1
    with pytest.raises(ConfigError, match="quoted string"):
        make(server_version=10.1)


@pytest.mark.parametrize("raw", [[], "server_site: DESY-HH"])
def test_config_must_be_a_mapping(raw):
    with pytest.raises(ConfigError, match="mapping"):
        Config(raw)


def test_empty_file_reports_the_missing_settings():
    with pytest.raises(ConfigError, match="kafka_broker_incoming, topic, instance"):
        Config(None)


def test_local_networks_are_parsed():
    conf = make(local_networks=["131.169.0.0/16", "2001:638:700::/48"])
    assert [str(n) for n in conf.local_networks] == ["131.169.0.0/16", "2001:638:700::/48"]


@pytest.mark.parametrize("value, message", [
    ("131.169.0.0/16", "must be a list"),
    (["131.169.0.0/33"], "131.169.0.0/33"),
    (["not-a-network"], "not-a-network"),
])
def test_bad_local_networks(value, message):
    with pytest.raises(ConfigError, match=message):
        make(local_networks=value)


def test_prefixes_are_cleaned_and_sorted_longest_first():
    conf = make(file_name_strip_prefixes=["/pnfs/desy.de/", "/pnfs/desy.de/cms/tier2", "/pnfs/desy.de"])
    assert conf.strip_prefixes == ["/pnfs/desy.de/cms/tier2", "/pnfs/desy.de"]


@pytest.mark.parametrize("value", ["/pnfs", ["pnfs/desy.de"], ["/"], [42]])
def test_bad_prefixes(value):
    with pytest.raises(ConfigError, match="file_name_strip_prefixes"):
        make(file_name_strip_prefixes=value)


def test_example_config_only_lacks_the_obligatory_values():
    with open(EXAMPLE_CONFIG) as f:
        raw = yaml.safe_load(f)
    conf = Config(dict(raw, server_site="DESY-HH", server_version="10.2.5", **KAFKA))
    assert conf.server_technology == "dcache"
    assert conf.strip_prefixes == []


def test_main_exits_2_on_bad_config(tmp_path, monkeypatch, caplog):
    config_file = tmp_path / "config.yaml"
    raw = dict(KAFKA, server_version="10.2.5")
    raw["config::logging"] = {"version": 1, "disable_existing_loggers": False}
    config_file.write_text(yaml.safe_dump(raw))
    monkeypatch.setattr(sys, "argv", ["wlcgConverter", str(config_file)])
    with caplog.at_level(logging.ERROR, logger="wlcgConverter"), pytest.raises(SystemExit) as exit_info:
        wlcgConverter.main()
    assert exit_info.value.code == 2
    assert "server_site" in caplog.text


def test_main_makes_new_files_private(tmp_path, monkeypatch):
    masks = []
    # recorded, not set: the umask is process-wide and would change pytest's own files
    monkeypatch.setattr(wlcgConverter.os, "umask", masks.append)
    monkeypatch.setattr(sys, "argv", ["wlcgConverter", str(tmp_path / "missing.yaml")])
    with pytest.raises(SystemExit):
        wlcgConverter.main()
    assert masks == [0o077]


def run_main(tmp_path, monkeypatch, text):
    """main() with a config file holding text; returns its exit code."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text(text)
    monkeypatch.setattr(sys, "argv", ["wlcgConverter", str(config_file)])
    with pytest.raises(SystemExit) as exit_info:
        wlcgConverter.main()
    return exit_info.value.code


def test_missing_config_file_exits_2(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(sys, "argv", ["wlcgConverter", str(tmp_path / "missing.yaml")])
    with caplog.at_level(logging.ERROR, logger="wlcgConverter"), pytest.raises(SystemExit) as exit_info:
        wlcgConverter.main()
    assert exit_info.value.code == 2
    assert "Could not read the configuration" in caplog.text and "missing.yaml" in caplog.text


@pytest.mark.parametrize("text, message", [
    ("server_site: [unclosed", "Could not read the configuration"),
    ("- a list\n- not a mapping", "must hold a YAML mapping"),
    (yaml.safe_dump(KAFKA), "config::logging is missing"),
    (yaml.safe_dump(dict(KAFKA, **{"config::logging": None})), "config::logging"),
    (yaml.safe_dump(dict(KAFKA, **{"config::logging": {"handlers": {}}})), "config::logging"),
    (yaml.safe_dump(dict(KAFKA, **{"config::logging": {"version": 1,
                                                       "handlers": {"h": {"class": "no.such.Handler"}}}})),
     "config::logging"),
])
def test_unusable_config_file_exits_2(tmp_path, monkeypatch, caplog, text, message):
    with caplog.at_level(logging.ERROR, logger="wlcgConverter"):
        assert run_main(tmp_path, monkeypatch, text) == 2
    assert message in caplog.text
    assert "Traceback" not in caplog.text


# --- input: file ---------------------------------------------------------------------------------

@pytest.fixture
def file_input(tmp_path, monkeypatch):
    """A readable billing directory and a writable folder for the read positions."""
    from wlcg import files
    (tmp_path / "billing").mkdir()
    (tmp_path / "state").mkdir()
    monkeypatch.setattr(files, "POSITIONS_FILE", str(tmp_path / "state" / "billing_positions.json"))
    return dict(input="file", billing_dir=str(tmp_path / "billing"), instance="cms",
                server_site="DESY-HH", server_version="10.2.5")


def test_input_defaults_to_kafka():
    assert make()["input"] == "kafka"


def test_input_must_be_kafka_or_file():
    with pytest.raises(ConfigError, match="'input' must be one of kafka, file, got 'files'"):
        make(input="files")


def test_file_input_needs_no_kafka_settings(file_input):
    conf = Config(file_input)
    assert (conf["input"], conf["billing_dir"]) == ("file", file_input["billing_dir"])


def test_file_input_needs_billing_dir_and_instance(file_input):
    with pytest.raises(ConfigError, match="obligatory settings missing: billing_dir, instance"):
        Config(dict(file_input, billing_dir=None, instance=None))


def test_billing_dir_must_exist(file_input, tmp_path):
    with pytest.raises(ConfigError, match="'billing_dir': no such directory"):
        Config(dict(file_input, billing_dir=str(tmp_path / "nowhere")))


def test_the_positions_folder_must_exist(file_input, tmp_path, monkeypatch):
    from wlcg import files
    monkeypatch.setattr(files, "POSITIONS_FILE", str(tmp_path / "missing" / "billing_positions.json"))
    with pytest.raises(ConfigError, match="must exist and be writable"):
        Config(file_input)
