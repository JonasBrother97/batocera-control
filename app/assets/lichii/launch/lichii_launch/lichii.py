"""Lichii plugin for batocera-launch.

Batocera EmulationStation writes system/game options to batocera.conf using the
features declared in es_features_switch2.cfg. This plugin applies those explicit
overrides to Lichii's qt-config.ini (system level) or to its per-game override
file custom/<title-id>.ini (game level), without touching settings the user
configured elsewhere in the app or in Lichii itself.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from batocera_common.dataclasses import cached_dataclass, cached_property
from batocera_launch.command import Command
from batocera_launch.emulator import Emulator
from batocera_launch.types import HotkeysContext

_logger = logging.getLogger(__name__)

LICHII_CONFIG = Path("/userdata/system/.config/lichii/qt-config.ini")
LICHII_CUSTOM_DIR = LICHII_CONFIG.parent / "custom"
LICHII_STOP = Path("/userdata/system/lichii/stop-lichii.sh")

# Batocera feature key -> (qt-config.ini section, Lichii key, value kind)
OPTION_MAP: dict[str, tuple[str, str, str]] = {
    # Display / renderer
    "fullscreen_mode": ("Renderer", "fullscreen_mode", "raw"),
    "yuzu_backend": ("Renderer", "backend", "raw"),
    "resolution_scale": ("Renderer", "resolution_setup", "raw"),
    "yuzu_ratio": ("Renderer", "aspect_ratio", "raw"),
    "vsync": ("Renderer", "use_vsync", "raw"),
    "scaling_filter": ("Renderer", "scaling_filter", "raw"),
    "aliasing_method": ("Renderer", "anti_aliasing", "raw"),
    "gpuaccuracy": ("Renderer", "gpu_accuracy", "raw"),
    "nvdec_emu": ("Renderer", "nvdec_emulation", "raw"),
    "accelerate_astc": ("Renderer", "accelerate_astc", "raw"),
    "astc_recompression": ("Renderer", "astc_recompression", "raw"),
    "anisotropy": ("Renderer", "max_anisotropy", "raw"),
    "async_shaders": ("Renderer", "use_asynchronous_shaders", "bool"),
    "async_gpu": ("Renderer", "use_asynchronous_gpu_emulation", "bool"),
    "hdr_mode": ("Renderer", "hdr_mode", "raw"),
    "precache_shaders": ("Renderer", "precache_shaders", "raw"),
    "native_async_draws": ("Renderer", "native_async_draws", "raw"),
    "frame_gen": ("Renderer", "frame_gen", "bool"),
    # CPU / core
    "cpuaccuracy": ("Cpu", "cpu_accuracy", "raw"),
    "multicore": ("Core", "use_multi_core", "bool"),
    "yuzu_memory_layout": ("Core", "memory_layout_mode", "raw"),
    # System / audio
    "dock_mode": ("System", "use_docked_mode", "raw"),
    "audio_mode": ("System", "sound_index", "raw"),
    "language": ("System", "language_index", "raw"),
    "region": ("System", "region_index", "raw"),
    "audio_engine": ("Audio", "output_engine", "raw"),
    "audio_volume": ("Audio", "volume", "raw"),
    # Controls
    "yuzu_rumble": ("Controls", "vibration_enabled", "bool"),
}

_TITLE_RE = re.compile(r"\[([0-9A-Fa-f]{16})\]")


def _normalize(kind: str, value: object) -> str:
    text = str(value).strip()
    if kind == "bool":
        return "true" if text.lower() in {"1", "true", "on", "yes"} else "false"
    return text


def _section_bounds(lines: list[str], section: str) -> tuple[int, int] | None:
    start = next((i for i, line in enumerate(lines) if line.strip() == f"[{section}]"), None)
    if start is None:
        return None
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].strip().startswith("[")),
        len(lines),
    )
    return start, end


def _ensure_section(lines: list[str], section: str) -> tuple[int, int]:
    bounds = _section_bounds(lines, section)
    if bounds is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"[{section}]")
        lines.append("")
        bounds = _section_bounds(lines, section)
    assert bounds is not None
    return bounds


def _set_line(lines: list[str], section: str, key: str, value: str) -> None:
    start, end = _ensure_section(lines, section)
    value_index = None
    marker_index = None
    for i in range(start + 1, end):
        stripped = lines[i].strip()
        if stripped.startswith(key + "="):
            value_index = i
        elif stripped.startswith(key + "\\default="):
            marker_index = i
    if value_index is not None:
        lines[value_index] = f"{key}={value}"
        if marker_index is not None:
            lines[marker_index] = f"{key}\\default=false"
        else:
            lines.insert(value_index, f"{key}\\default=false")
        return
    if marker_index is not None:
        lines[marker_index] = f"{key}\\default=false"
        lines.insert(marker_index + 1, f"{key}={value}")
    else:
        lines.insert(end, f"{key}\\default=false")
        lines.insert(end + 1, f"{key}={value}")


def _set_use_global(
    lines: list[str], section: str, key: str, use_global: bool, *, create: bool = True
) -> None:
    start, end = (
        _ensure_section(lines, section) if create else (_section_bounds(lines, section) or (None, None))
    )
    if start is None or end is None:
        return
    target = f"{key}\\use_global"
    for i in range(start + 1, end):
        if lines[i].strip().startswith(target + "="):
            lines[i] = f"{target}={'true' if use_global else 'false'}"
            return
    if use_global and not create:
        return
    lines.insert(end, f"{target}={'true' if use_global else 'false'}")


def _read_lines(path: Path) -> list[str]:
    try:
        return path.read_text().splitlines()
    except FileNotFoundError:
        return []


def _write_lines(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n")


def _title_id(rom_path: Path) -> str | None:
    match = _TITLE_RE.search(rom_path.name)
    return match.group(1).upper() if match else None


def apply_config(
    system_map: dict[str, str],
    game_map: dict[str, str],
    folder_map: dict[str, str],
    rom_path: Path,
    global_path: Path = LICHII_CONFIG,
    custom_dir: Path = LICHII_CUSTOM_DIR,
) -> tuple[list[str], list[str]]:
    """Apply explicit batocera.conf overrides. Returns (global_keys, game_keys)."""
    global_lines = _read_lines(global_path)
    global_changed = False
    global_keys: list[str] = []
    game_values: dict[str, tuple[str, str, str]] = {}

    for feature_key, (section, option_key, kind) in OPTION_MAP.items():
        if feature_key in game_map:
            game_values[feature_key] = (section, option_key, _normalize(kind, game_map[feature_key]))
            continue
        value = folder_map.get(feature_key, system_map.get(feature_key))
        if value is None:
            continue
        _set_line(global_lines, section, option_key, _normalize(kind, value))
        global_keys.append(feature_key)
        global_changed = True

    if global_changed:
        _write_lines(global_path, global_lines)

    game_keys = sorted(game_values)
    title_id = _title_id(rom_path)
    if title_id is None and game_keys:
        _logger.warning(
            "Lichii: ROM has no title ID in filename, ignoring per-game options: %s", rom_path.name
        )
        game_keys = []
    if title_id is not None:
        custom_path = custom_dir / f"{title_id}.ini"
        custom_exists = custom_path.is_file()
        if game_keys or custom_exists:
            custom_lines = _read_lines(custom_path)
            for feature_key, (section, option_key, value) in game_values.items():
                _set_line(custom_lines, section, option_key, value)
                _set_use_global(custom_lines, section, option_key, False)
            # Clear old Lichii per-game overrides for options reset in Batocera menu.
            managed = {
                feature_key: (section, option_key)
                for feature_key, (section, option_key, _kind) in OPTION_MAP.items()
                if feature_key not in game_values
            }
            for section, option_key in managed.values():
                _set_use_global(custom_lines, section, option_key, True, create=False)
            _write_lines(custom_path, custom_lines)

    return global_keys, game_keys


@cached_dataclass
class Lichii(Emulator):
    @cached_property
    def hotkeygen_context(self) -> HotkeysContext:
        return {"name": "lichii", "keys": {"exit": str(LICHII_STOP)}}

    @property
    def execution_path(self) -> Path | None:
        return Path("/userdata/system")

    async def configure(self) -> Command:
        system_maps = getattr(self.config.system_settings, "maps", [])
        game_map = dict(system_maps[0]) if len(system_maps) > 0 else {}
        folder_map = dict(system_maps[1]) if len(system_maps) > 1 else {}
        system_map = dict(system_maps[2]) if len(system_maps) > 2 else {}
        global_keys, game_keys = apply_config(
            system_map,
            game_map,
            folder_map,
            Path(self.config.rom),
        )
        if global_keys or game_keys:
            _logger.info(
                "Lichii settings from Batocera menu: system=%s game=%s",
                ",".join(global_keys) or "-",
                ",".join(game_keys) or "-",
            )

        appimage_dir = Path("/userdata/system/lichii/appimages")
        appimage = appimage_dir / "lichii-linux-x86_64-pgo.AppImage"
        if not appimage.is_file():
            candidates = sorted(appimage_dir.glob("*.AppImage"))
            if not candidates:
                raise FileNotFoundError(f"Lichii AppImage not found in {appimage_dir}")
            appimage = candidates[0]
        appimage.chmod(appimage.stat().st_mode | 0o111)

        env = {
            "HOME": "/userdata/system",
            "XDG_CONFIG_HOME": "/userdata/system/.config",
            "XDG_DATA_HOME": "/userdata/system/.local/share",
            "XDG_CACHE_HOME": "/userdata/system/.cache",
            "LANG": "en_US.utf8",
        }
        return Command(args=[str(appimage), "--fullscreen", str(self.config.rom)], env=env)
