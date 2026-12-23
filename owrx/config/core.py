from owrx.config import ConfigError
from configparser import ConfigParser
from pathlib import Path
from typing import List, Optional
import os


class CoreConfig(object):
    defaultSearchLocations = ["./openwebrx.conf", "/etc/openwebrx/openwebrx.conf"]

    defaults = {
        "core": {
            "data_directory": "/var/lib/openwebrx",
            "temporary_directory": "/tmp",
            "log_level": "INFO",
            "temperature_sensor": "/sys/class/thermal/thermal_zone0/temp",
        },
        "web": {
            "port": 8073,
            "ipv6": True,
            # won't work this way because values must be strings, but this is effectively the way it behaves.
            #"bind_address": None,
        },
        "letsencrypt": {
            "domains": "",
            "email": "",
            "staging": "false",
            "renew_days": "30",
            "challenge_port": "80",
            "https_port": "",
            "config_dir": "",
        },
        "aprs": {
            "symbols_path": "/usr/share/aprs-symbols/png"
        }
    }

    sharedConfig = None

    @staticmethod
    def load(file: Path = None):

        def expand_base(base: Path):
            # check if config exists
            if not base.exists() or not base.is_file():
                return []
            # every location can additionally have a directory containing config overrides
            # this directory must have the same name, with the ".d" suffix
            override_dir = Path(str(base) + ".d")
            # check if override dir exists
            if not override_dir.exists() or not override_dir.is_dir():
                return [base]
            # load all .conf files from the override dir
            overrides = override_dir.glob("*.conf")
            return [base] + [o for o in overrides if o.is_file()]

        if file is None:
            bases = [Path(b) for b in CoreConfig.defaultSearchLocations]
        else:
            bases = [file]
        configFiles = [o for b in bases for o in expand_base(b)]

        config = ConfigParser()
        # set up config defaults
        config.read_dict(CoreConfig.defaults)
        # read the allocated files
        config.read(configFiles)

        CoreConfig.sharedConfig = config

    def __init__(self):
        config = CoreConfig.sharedConfig
        self.data_directory = config.get("core", "data_directory")
        CoreConfig.checkDirectory(self.data_directory, "data_directory")
        self.temporary_directory = config.get("core", "temporary_directory")
        CoreConfig.checkDirectory(self.temporary_directory, "temporary_directory")
        self.log_level = config.get("core", "log_level")
        self.web_port = config.getint("web", "port")
        self.web_ipv6 = config.getboolean("web", "ipv6")
        self.web_bind_address = config.get("web", "bind_address", fallback=None)
        self.web_trusted_proxies = config.get("web", "trusted_proxies", fallback=None)
        self.aprs_symbols_path = config.get("aprs", "symbols_path")
        self.temperature_sensor = config.get("core", "temperature_sensor")

        self.letsencrypt_domains = [d.strip() for d in config.get("letsencrypt", "domains").split(",") if d.strip()]
        self.letsencrypt_email = config.get("letsencrypt", "email", fallback=None) or None
        self.letsencrypt_staging = config.getboolean("letsencrypt", "staging")
        self.letsencrypt_renew_days = config.getint("letsencrypt", "renew_days")
        self.letsencrypt_challenge_port = config.getint("letsencrypt", "challenge_port")
        self.letsencrypt_https_port = int(config.get("letsencrypt", "https_port") or self.web_port)
        self.letsencrypt_config_dir = config.get("letsencrypt", "config_dir") or os.path.join(self.data_directory, "letsencrypt")

        # Store trusted proxies in a list of string form
        if self.web_trusted_proxies is not None:
            self.web_trusted_proxies = [ip.strip() for ip in self.web_trusted_proxies.split(',')]

    @staticmethod
    def checkDirectory(dir, key):
        if not os.path.exists(dir):
            raise ConfigError(key, "{dir} doesn't exist".format(dir=dir))
        if not os.path.isdir(dir):
            raise ConfigError(key, "{dir} is not a directory".format(dir=dir))
        if not os.access(dir, os.W_OK):
            raise ConfigError(key, "{dir} is not writable".format(dir=dir))

    def get_web_port(self) -> int:
        return self.web_port

    def get_web_ipv6(self) -> bool:
        return self.web_ipv6

    def get_web_bind_address(self) -> Optional[str]:
        return self.web_bind_address

    def get_web_trusted_proxies(self) -> Optional[List[str]]:
        return self.web_trusted_proxies

    def get_data_directory(self) -> str:
        return self.data_directory

    def get_temporary_directory(self) -> str:
        return self.temporary_directory

    def get_aprs_symbols_path(self) -> str:
        return self.aprs_symbols_path

    def get_log_level(self) -> str:
        return self.log_level

    def get_temperature_sensor(self):
        return self.temperature_sensor

    def get_letsencrypt_enabled(self) -> bool:
        return len(self.letsencrypt_domains) > 0

    def get_letsencrypt_domains(self) -> List[str]:
        return self.letsencrypt_domains

    def get_letsencrypt_email(self) -> Optional[str]:
        return self.letsencrypt_email

    def get_letsencrypt_staging(self) -> bool:
        return self.letsencrypt_staging

    def get_letsencrypt_renew_days(self) -> int:
        return self.letsencrypt_renew_days

    def get_letsencrypt_challenge_port(self) -> int:
        return self.letsencrypt_challenge_port

    def get_letsencrypt_https_port(self) -> int:
        return self.letsencrypt_https_port

    def get_letsencrypt_config_dir(self) -> str:
        return self.letsencrypt_config_dir
