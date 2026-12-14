"""Extras recipes + parsers (pure stdlib, unit-testable).

Recipes install ONLY under /userdata so they survive batocera-upgrade
(the squashfs base is replaced; userdata is never touched).
"""
from __future__ import annotations

import re

CLONEHERO_RECIPE = {
    "name": "clonehero",
    "title": "Clone Hero",
    "version": "v1.1.0.6169-final",
    "url": ("https://github.com/clonehero-game/releases/releases/download/"
            "v1.1.0.6169-final/Linux.x86_64-Standalone.tar"),
    "sha1": "701467079702147b4ba8a5abba85fadd1e8c4b4f",
    "binary": "/userdata/roms/ports/CloneHero/Standalone/clonehero",
    "launcher": "/userdata/roms/ports/CloneHero.sh",
    "install_dir": "/userdata/roms/ports/CloneHero",
    "songs_dir": "/userdata/system/.clonehero/Songs",
    "data_dir": "/userdata/system/.clonehero",
}

_PKG_RE = re.compile(r"^[a-z0-9@._+\-]+$")


def valid_package_name(name: str) -> bool:
    return bool(_PKG_RE.fullmatch(name or ""))


_SONGS_LINK = "/userdata/system/.clonehero/Songs"
_SONGS_ALLOWED_PREFIXES = ("/userdata/", "/mnt/", "/media/")


def valid_songs_path(path: str) -> bool:
    """User-defined songs folder: absolute path on user storage areas only."""
    p = (path or "").strip()
    if not p.startswith("/") or len(p) > 512 or '"' in p or "\n" in p or "\r" in p:
        return False
    if ".." in p.split("/"):
        return False
    return p.startswith(_SONGS_ALLOWED_PREFIXES)


SONGS_PRESETS = {
    "local": "/userdata/system/.clonehero/Songs",
    "talos": "/userdata/roms/ports/CloneHero/Songs",
}


def parse_pacman_q(text: str) -> list[dict]:
    """`pacman -Q` output: one `name version` pair per line."""
    out = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and valid_package_name(parts[0]):
            out.append({"name": parts[0], "version": parts[1]})
    return out


def parse_store_list(text: str) -> list[str]:
    """Defensive parse of `batocera-store list` (format may vary)."""
    names: list[str] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith(("/", "#")):
            continue
        token = line.split()[0].strip("[]()")
        if valid_package_name(token) and token not in names:
            names.append(token)
    return names
