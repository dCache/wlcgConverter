"""Validated configuration for wlcgConverter."""

import os

from . import files
from .net import parse_network


class ConfigError(Exception):
    """A setting is missing or invalid; main() exits with code 2."""
    pass


# v1 switches; a blank one counts as absent and falls back to its default
SWITCH_DEFAULTS = {
    "local_dump": False,
    "send_data": False,
    "verbose": False,
    "ip_filter_is_active": False,
}

INPUTS = ("kafka", "file")
KAFKA_KEYS = ("kafka_broker_incoming", "topic")
AMQ_KEYS = ("amq_host", "amq_topic", "amq_port_tls", "amq_ca_certs")
DEFAULT_SCITAGS_URL = "https://scitags.org/api.json"


class Config(dict):
    """
    The YAML config as a dict (empty values dropped, so every v1 key keeps working via
    conf["key"] / conf.get("key")), plus the checked and pre-parsed v2 schema settings
    as attributes. Bad settings raise ConfigError here, at startup, not per record.
    """

    def __init__(self, raw):
        """raw: the parsed YAML file. Raises ConfigError on the first bad setting."""
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ConfigError("the config file must hold a YAML mapping")
        super().__init__({k: v for k, v in raw.items() if v is not None})
        self._check_v1_keys()

        self.server_technology = self._string("server_technology", "dcache")
        self.server_site = self._required("server_site", "the WLCG site name, e.g. 'DESY-HH'")
        self.server_version = self._required("server_version", "the dCache release, e.g. '10.2.5'")
        self.storage_instance = self._string("storage_instance", str(self.get("instance", "")))
        self.local_networks = self._networks("local_networks")
        self.strip_prefixes = self._prefixes("file_name_strip_prefixes")
        self.ip_filter_networks = self._ip_filter_networks()

        self.scitags_url = self._string("scitags_url", DEFAULT_SCITAGS_URL)
        if not self.scitags_url.startswith("https://"):
            raise ConfigError("'scitags_url' must be an https:// URL, got %r" % self.scitags_url)
        # no cache file by default: the bundled copy is the fallback
        self.scitags_cache_file = self._string("scitags_cache_file", "") or None

    def _check_v1_keys(self):
        """Defaults for the v1 switches, and the keys the enabled outputs need."""
        for key, default in SWITCH_DEFAULTS.items():
            self.setdefault(key, default)
            if not isinstance(self[key], bool):
                raise ConfigError("'%s' must be True or False, got %r" % (key, self[key]))
        self["protocol"] = self._string("protocol", "Xrootd")
        self["input"] = self._string("input", "kafka")
        if self["input"] not in INPUTS:
            raise ConfigError("'input' must be one of %s, got %r" % (", ".join(INPUTS), self["input"]))

        missing = [key for key in KAFKA_KEYS if key not in self] if self["input"] == "kafka" else []
        if self["input"] == "file" and "billing_dir" not in self:
            missing.append("billing_dir")
        if "instance" not in self:
            missing.append("instance")
        if self["local_dump"] and "path_to_converted_json_file" not in self:
            missing.append("path_to_converted_json_file")
        if self["send_data"]:
            # records go to the broker over TLS only, verified against amq_ca_certs
            missing += [key for key in AMQ_KEYS if key not in self]
            has_cert = "path_to_cert" in self and "path_to_key" in self
            has_password = "username" in self and "password" in self
            if not (has_cert or has_password):
                missing.append("path_to_cert + path_to_key, or username + password")
        if missing:
            raise ConfigError("obligatory settings missing: %s" % ", ".join(missing))

        if self["send_data"]:
            self["amq_port_tls"] = self._port("amq_port_tls")
            for key in ("amq_ca_certs", "path_to_cert", "path_to_key"):
                if key in self and not os.path.isfile(str(self[key])):
                    raise ConfigError("'%s': no such file: %s" % (key, self[key]))

        if self["input"] == "file":
            self._check_file_input()

    def _check_file_input(self):
        """The billing directory must be readable and the folder of the read positions writable."""
        billing_dir = str(self["billing_dir"])
        if not os.path.isdir(billing_dir):
            raise ConfigError("'billing_dir': no such directory: %s" % billing_dir)
        if not os.access(billing_dir, os.R_OK | os.X_OK):
            raise ConfigError("'billing_dir': %s is not readable by this user" % billing_dir)
        self["billing_dir"] = billing_dir
        folder = os.path.dirname(files.POSITIONS_FILE)
        if not (os.path.isdir(folder) and os.access(folder, os.W_OK | os.X_OK)):
            raise ConfigError("the read positions are kept in %s: that folder must exist and be writable "
                              "by this user" % folder)

    def _string(self, key, default):
        """The setting as a stripped string, default if it is absent or blank."""
        value = self.get(key, default)
        if not isinstance(value, str):
            # an unquoted 10.10 would silently become the float 10.1
            raise ConfigError("'%s' must be a quoted string, got %r" % (key, value))
        # a blank value means "use the default", like an empty one
        return value.strip() or default

    def _port(self, key):
        """The setting as a TCP port number; the example config quotes it, so "61123" counts too."""
        value = self[key]
        # True is an int in Python, but not a port
        if isinstance(value, int) and not isinstance(value, bool):
            port = value
        elif isinstance(value, str) and value.strip().isdecimal():
            port = int(value)
        else:
            port = 0
        if not 1 <= port <= 65535:
            raise ConfigError("'%s' must be a port number from 1 to 65535, got %r" % (key, value))
        return port

    def _required(self, key, what):
        """Like _string, but a missing or blank value raises ConfigError, naming what to set."""
        value = self._string(key, "")
        if not value:
            raise ConfigError("'%s' is obligatory: set it to %s" % (key, what))
        return value

    def _networks(self, key):
        """The setting as a list of ip_network objects."""
        cidrs = self.get(key, [])
        if not isinstance(cidrs, list):
            raise ConfigError("'%s' must be a list of CIDRs" % key)
        try:
            return [parse_network(cidr) for cidr in cidrs]
        except ValueError as e:
            raise ConfigError("'%s': %s" % (key, e))

    def _ip_filter_networks(self):
        """
        The v1 IP filter subnets as ip_network objects; [] when the filter is off. One family
        is enough; a half-set family, a wrong family or no subnet at all is an error.
        """
        if not self["ip_filter_is_active"]:
            return []
        networks = []
        for version in (4, 6):
            address_key, cidr_key = "ipv%d_network_address" % version, "ipv%d_cidr" % version
            given = [key for key in (address_key, cidr_key) if key in self]
            if not given:
                continue
            if len(given) == 1:
                raise ConfigError("'%s' and '%s' must be set together" % (address_key, cidr_key))
            try:
                network = parse_network("%s/%s" % (self[address_key], self[cidr_key]))
            except ValueError as e:
                raise ConfigError("'%s', '%s': %s" % (address_key, cidr_key, e))
            if network.version != version:
                raise ConfigError("'%s' must be an IPv%d address, got %r" % (address_key, version, self[address_key]))
            networks.append(network)
        if not networks:
            raise ConfigError("ip_filter_is_active is True: set ipv4_network_address and ipv4_cidr, "
                              "or ipv6_network_address and ipv6_cidr, or both")
        return networks

    def _prefixes(self, key):
        """The setting as a list of absolute paths, trailing '/' removed, longest first."""
        prefixes = self.get(key, [])
        if not isinstance(prefixes, list):
            raise ConfigError("'%s' must be a list of absolute paths" % key)
        cleaned = set()
        for prefix in prefixes:
            if not isinstance(prefix, str) or not prefix.startswith('/') or not prefix.rstrip('/'):
                raise ConfigError("'%s': %r is not an absolute path below '/'" % (key, prefix))
            cleaned.add(prefix.rstrip('/'))
        # longest first, so the first prefix that matches is the longest one
        return sorted(cleaned, key=len, reverse=True)
