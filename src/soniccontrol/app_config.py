from enum import Enum
import os
from pathlib import Path
import sys
from typing import Final

import attrs
from sonic_protocol.schema import Version
from importlib.metadata import version
import re


def get_version_tag() -> str:
    version_desc = version("soniccontrol")
    regex = r"^v?(?P<tag>\d+\.\d+\.\d+(?:-[a-zA-Z]+)?).*"
    match_result = re.match(regex, version_desc)
    if match_result is None:
        raise Exception("Version tag not parsable")
    return match_result.group("tag")

class System(Enum):
    WINDOWS = "win32"
    LINUX = "linux"
    MAC = "darwin"
    UNKNOWN = "unknown"

def decode_platform() -> System:
    platform: System = System.UNKNOWN
    if sys.platform == System.WINDOWS.value:
        platform = System.WINDOWS
    elif sys.platform == System.LINUX.value:
        platform = System.LINUX
    elif sys.platform == System.MAC.value:
        platform = System.MAC
    return platform

def create_appdata_directory(system: System, dir_name: str) -> Path:
    match system:
        case System.LINUX:
            return Path.home() / ("." + dir_name)
        case System.WINDOWS:
            return Path(os.environ['APPDATA']) / dir_name
        case System.MAC:
            return Path("/Library/Application Support") / dir_name
    assert (False)



PLATFORM: Final[System] = decode_platform()
SOFTWARE_VERSION: Final[Version] = Version.to_version(get_version_tag())
APP_DATA_DIR: Final[Path] = create_appdata_directory(PLATFORM, "SonicControl")
PLUGIN_DIR: Final[Path] = APP_DATA_DIR / "plugins"
PLUGIN_DATA_DIR: Final[Path] = APP_DATA_DIR / "plugin_data"

def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        # In one-dir mode, executable's folder is dist/YourApp/
        exe_dir = Path(sys.executable).parent
        # _internal is a sibling folder inside dist/YourApp/
        internal_dir = exe_dir / "_internal"
        return internal_dir
    else:
    # From source code, adjust as needed to point to project dir or resources
        return Path(__file__).resolve().parents[2]

SONIC_CONTROL_BASE_DIR = get_base_dir()

ENCODING: Final[str] = "utf-8"

def get_simulation_exe() -> Path | None:
    if "FIRMWARE_BUILD_DIR_PATH" not in os.environ:
        return None
    firmware_build_dir = Path(os.environ["FIRMWARE_BUILD_DIR_PATH"]).expanduser().resolve()
    if PLATFORM == System.WINDOWS:
        return firmware_build_dir / "windows/platform_windows/src/device/device_main.exe"
    return firmware_build_dir / "linux/platform_linux/src/device/device_main"

@attrs.define()
class AppConfig:
    remote_server_url: str | None = attrs.field(default=None)
    spinbox_repeat_mode: str = attrs.field(default="slow")

APP_CONFIG = AppConfig() # This variable can be changed depending on the cmd args. Is done in sonic control gui
