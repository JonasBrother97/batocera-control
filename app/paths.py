"""Configurable locations.

Defaults match a stock Batocera, but nothing here is assumed: every entry
can be overridden from the app's Settings and persisted in settings.json.
Templates may reference other entries in braces, e.g.
"roms": "{userdata}/roms".
"""

from __future__ import annotations

import json
import os
from pathlib import Path

DATA_DIR = Path(os.environ.get("BATOCERA_CONTROL_DATA", "/data"))
SETTINGS_FILE = DATA_DIR / "settings.json"

DEFAULT_PATHS: dict[str, str] = {
    # Batocera share
    "userdata": "/userdata",
    "roms": "{userdata}/roms",
    "configs": "{userdata}/system/configs",
    "saves": "{userdata}/saves",
    "system": "{userdata}/system",
    "bios": "{userdata}/bios",
    "decorations": "{userdata}/decorations",
    # files the manager touches
    "batocera_conf": "{system}/batocera.conf",
    "logs": "{system}/logs",
    "imports": "{system}/imports",
    "agent_dir": "{system}/batocera-control",
    "shaders": "/usr/share/batocera/shaders",
    "es_features": "/usr/share/emulationstation/es_features.cfg",
    "es_systems": "/usr/share/emulationstation/es_systems.cfg",
    # per-emulator trees
    "rpcs3": "{configs}/rpcs3",
    "eden": "{configs}/eden",
    "ryujinx": "{configs}/Ryujinx",
    "lichii_data": "{system}/.local/share/lichii",
    # user NAND: where updates/DLC are installed (not nand/system, which is firmware/tickets)
    "eden_user_nand": "{eden}/nand/user/Contents/registered",
    "ryujinx_user_nand": "{ryujinx}/bis/user/Contents/registered",
    "lichii_user_nand": "{lichii_data}/nand/user/Contents/registered",
    "rpcs3_dev_hdd0_fallback": "{saves}/ps3/rpcs3/dev_hdd0",
    # where update/DLC files are expected (relative to roms by default)
    "updates_root": "{roms}",
    # same tree, as seen from an SMB share (share-relative)
    "share_roms": "roms",
}

_override: dict[str, str] = {}


def load() -> None:
    global _override
    try:
        data = json.loads(SETTINGS_FILE.read_text())
    except Exception:
        _override = {}
        return
    raw = data.get("paths") or {}
    _override = {k: v for k, v in raw.items() if isinstance(v, str) and v.strip()}


def save(paths: dict[str, str]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(SETTINGS_FILE.read_text())
    except Exception:
        data = {}
    data["paths"] = {k: v for k, v in paths.items() if v}
    SETTINGS_FILE.write_text(json.dumps(data, indent=2))
    SETTINGS_FILE.chmod(0o600)
    load()


def is_custom() -> dict[str, bool]:
    return {k: (k in _override) for k in DEFAULT_PATHS}


def effective() -> dict[str, str]:
    merged = dict(DEFAULT_PATHS)
    merged.update(_override)
    resolved: dict[str, str] = {}

    def resolve(key: str, seen: tuple = ()) -> str:
        if key in resolved:
            return resolved[key]
        if key in seen:
            return merged.get(key, "")
        raw = merged.get(key, "")
        out = raw
        for _ in range(5):
            if "{" not in out:
                break
            for other in list(merged):
                token = "{" + other + "}"
                if token in out:
                    out = out.replace(token, resolve(other, seen + (key,)))
        resolved[key] = out
        return out

    for key in merged:
        resolve(key)
    return resolved


def get(name: str, **parts: str) -> str:
    base = effective().get(name, "")
    if parts:
        try:
            base = base.format(**parts)
        except (KeyError, IndexError):
            pass
    return base


def reset(names: list[str] | None = None) -> None:
    try:
        data = json.loads(SETTINGS_FILE.read_text())
    except Exception:
        return
    raw = data.get("paths") or {}
    if names is None:
        raw = {}
    else:
        for n in names:
            raw.pop(n, None)
    data["paths"] = raw
    SETTINGS_FILE.write_text(json.dumps(data, indent=2))
    SETTINGS_FILE.chmod(0o600)
    load()


load()
