#!/usr/bin/python3
"""Entry point called by EmulationStation for the Nintendo Switch 2 (Lichii) system."""

from __future__ import annotations

import sys
from pathlib import Path

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# ES expands %EMULATOR% from es_systems; make sure an empty placeholder still resolves to plug-in.
if "-emulator" in sys.argv:
    idx = sys.argv.index("-emulator")
    if idx + 1 < len(sys.argv) and not sys.argv[idx + 1]:
        sys.argv[idx + 1] = "lichii"

from batocera_launch.config import config as config_mod  # noqa: E402
from batocera_launch.config import defaults  # noqa: E402

_original_load_system_defaults = defaults.load_system_defaults


def _load_system_defaults(system_name: str):
    if system_name != "switch2":
        return _original_load_system_defaults(system_name)
    return {
        "emulator": "lichii",
        "core": "lichii",
        "videomode": "default",
        "ratio": "auto",
        "video_threaded": False,
        "smooth": True,
        "rewind": False,
        "bezel": "none",
        "forceNoBezel": True,
        "hud_support": False,
    }


defaults.load_system_defaults = _load_system_defaults
config_mod.load_system_defaults = _load_system_defaults

from batocera_launch.cli.main import main  # noqa: E402

if __name__ == "__main__":
    main()
