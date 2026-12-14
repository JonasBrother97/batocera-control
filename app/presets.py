"""Per-preset configuration: where the app lives and how it is launched.

Nothing is hardcoded per app: every preset gets the same knobs, stored in
settings.json under "presets". Defaults are derived from the configurable
paths, so a preset can live outside Ports and even stay hidden.

    {
      "dir": "/userdata/system/lichii/appimages",   # where the binary lives
      "launcher_mode": "ports" | "none" | "custom",
      "launcher_path": "",                          # used when mode=custom
      "args": "",                                   # appended to the exec line
      "env": "VAR=value\nOTHER=1",                  # exported before exec
      "extra": {}                                   # per-app extras (e.g. songs)
    }
"""
from __future__ import annotations

import json
from pathlib import Path

from paths import DATA_DIR, SETTINGS_FILE, get as pget

MODES = ("ports", "none", "custom")


def _defaults(slug: str) -> dict:
    """Generic defaults: a folder per app under userdata/system."""
    return {
        "dir": f"{pget('system')}/{slug}",
        "launcher_mode": "ports",
        "launcher_path": "",
        "args": "",
        "env": "",
        "extra": {},
    }


def _read() -> dict:
    try:
        data = json.loads(SETTINGS_FILE.read_text())
    except Exception:
        return {}
    presets = data.get("presets") or {}
    return presets if isinstance(presets, dict) else {}


def _write(presets: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(SETTINGS_FILE.read_text())
    except Exception:
        data = {}
    data["presets"] = presets
    SETTINGS_FILE.write_text(json.dumps(data, indent=2))
    SETTINGS_FILE.chmod(0o600)


def config(slug: str) -> dict:
    base = _defaults(slug)
    saved = _read().get(slug) or {}
    for k, v in saved.items():
        if k in base and isinstance(v, type(base[k])) or k == "extra":
            base[k] = v
    if base["launcher_mode"] not in MODES:
        base["launcher_mode"] = "ports"
    return base


def launcher_path(slug: str, cfg: dict | None = None,
                  launcher_name: str = "") -> str:
    """Empty string means 'no launcher' (hidden)."""
    cfg = cfg or config(slug)
    mode = cfg["launcher_mode"]
    if mode == "none":
        return ""
    if mode == "custom":
        return (cfg.get("launcher_path") or "").strip()
    name = (launcher_name or f"{slug}.sh").strip()
    if not name.endswith(".sh"):
        name += ".sh"
    return f"{pget('roms')}/ports/{name}"


def save(slug: str, patch: dict) -> dict:
    presets = _read()
    cur = presets.get(slug) or {}
    for key in ("dir", "launcher_mode", "launcher_path", "args", "env"):
        if key in patch and isinstance(patch[key], str):
            cur[key] = patch[key].strip()
    if "extra" in patch and isinstance(patch["extra"], dict):
        cur["extra"] = {**cur.get("extra", {}), **patch["extra"]}
    if cur.get("launcher_mode") not in MODES:
        cur["launcher_mode"] = "ports"
    presets[slug] = cur
    _write(presets)
    return config(slug)


def all_configs(slugs: list[str]) -> dict:
    return {s: config(s) for s in slugs}
