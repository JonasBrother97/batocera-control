"""SMB source for user-provided update/DLC files.

The files live on a Samba share (by default the Batocera box's own guest
share `share`, which also serves the Talos-backed roms/ tree). Uses the
system `smbclient` binary; passwords go through a temporary authfile
(0700 dir), never argv.

Layout discovered on the user's share:
  roms/switch_update/update/*.nsp
  roms/switch_update/dlc/*.nsp
  roms/switch2_update/update/*.nsp
  roms/switch2_update/dlc/*.nsp
PS3 packages (.pkg/.rap) are expected under similar update folders.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ssh_exec import TMP_DIR

UPDATE_EXTS = (".pkg", ".rap", ".nsp", ".xci")
FETCH_EXTS = UPDATE_EXTS + (".cia", ".vpk", ".zip")

# Directories never descended during scan (game roms, saves, bios and
# emulator config trees are large and are not update/DLC sources).
_SKIP_PATHS = {
    "roms/switch",
    "roms/switch2",
    "system",
    "bios",
    "saves",
    "screenshots",
    "themes",
    "decorations",
    "music",
    "recordings",
    "kodi",
    "tmpf",
}


@dataclass
class SmbConfig:
    host: str = ""
    share: str = "share"
    user: str = ""  # empty = guest
    password: str = ""


def _smbclient(cfg: SmbConfig, commands: str, timeout: int = 120) -> str:
    TMP_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    args = ["smbclient", f"//{cfg.host}/{cfg.share}", "-c", commands]
    authfile = None
    try:
        if cfg.user:
            fd, authfile = tempfile.mkstemp(dir=str(TMP_DIR), prefix="smb-auth-")
            with os.fdopen(fd, "w") as fh:
                fh.write(f"username = {cfg.user}\npassword = {cfg.password}\n")
            os.chmod(authfile, 0o600)
            args += ["-A", authfile]
        else:
            args += ["-N"]
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    finally:
        if authfile:
            try:
                os.unlink(authfile)
            except OSError:
                pass
    out = proc.stdout or ""
    if proc.returncode != 0 and "Error" in (proc.stderr or ""):
        raise RuntimeError(f"smbclient failed: {(proc.stderr or '').strip()[-300:]}")
    if proc.returncode != 0 and "NT_STATUS" in out:
        raise RuntimeError(f"smbclient failed: {out.strip()[-300:]}")
    return out


_LINE_RE = re.compile(r"^\s+(.+?)\s+(D|N|A|H|S)\s+(\d+)\s+")


def _parse_ls(out: str) -> list[dict]:
    entries = []
    for line in out.splitlines():
        m = _LINE_RE.match(line)
        if not m:
            continue
        name = m.group(1).strip()
        if name in (".", ".."):
            continue
        entries.append({"name": name, "is_dir": m.group(2) == "D", "size": int(m.group(3))})
    return entries


def _q(path: str) -> str:
    if '"' in path:
        raise ValueError("path contains a double quote")
    return f'"{path}"'


def list_dir(cfg: SmbConfig, path: str = "") -> list[dict]:
    path = path.strip("/")
    cmds = f"cd {_q(path)}; ls" if path else "ls"
    entries = _parse_ls(_smbclient(cfg, cmds, timeout=60))
    for e in entries:
        e["path"] = f"{path}/{e['name']}" if path else e["name"]
    entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
    return entries


# Canonical update/DLC source folders on the share (user convention, 10/12/2026).
# exts=None means folder-based packages (extracted game/DLC folders).
UPDATE_SOURCES = [
    {"system": "ps3", "prefix": "roms/ps3_update", "exts": (".pkg", ".rap")},
    {"system": "ps4", "prefix": "roms/ps4_update", "exts": None},
    {"system": "xbox360", "prefix": "roms/xbox360_update", "exts": None},
    {"system": "switch", "prefix": "roms/switch_update", "exts": (".nsp", ".xci")},
    {"system": "switch2", "prefix": "roms/switch2_update", "exts": (".nsp", ".xci")},
    {"system": "wiiu", "prefix": "roms/wiiu_update", "exts": None},
    {"system": "psvita", "prefix": "roms/psvita_update", "exts": (".zip", ".vpk")},
    {"system": "3ds", "prefix": "roms/3ds_update", "exts": (".cia",)},
    {"system": "psp", "prefix": "roms/psp_update", "exts": None},
]


def _walk_prefix(cfg: SmbConfig, prefix: str, max_depth: int = 3) -> list[dict]:
    """Collect everything under a convention folder (files + package folders)."""
    out: list[dict] = []
    queue: list[tuple[str, int]] = [(prefix, 0)]
    seen: set[str] = set()
    while queue:
        path, depth = queue.pop(0)
        if path in seen:
            continue
        seen.add(path)
        try:
            entries = list_dir(cfg, path)
        except Exception:
            continue
        for e in entries:
            if e["name"] in ("gamelist.xml", "_info.txt"):
                continue
            rel = e["path"][len(prefix) :].strip("/")
            parts = rel.split("/") if rel else []
            if e["is_dir"]:
                # update/<GameFolder> and dlc/<GameFolder> are the packages.
                if len(parts) == 2:
                    out.append({**e, "kind": "folder"})
                if depth < max_depth:
                    queue.append((e["path"], depth + 1))
            else:
                out.append({**e, "kind": "file"})
    return out


def scan(cfg: SmbConfig, max_depth: int = 4, cap: int = 300) -> list[dict]:
    """Auto-discovery: convention update folders first, then a bounded walk."""
    found: list[dict] = []
    seen_paths: set[str] = set()

    def add(entry: dict, system: str | None = None) -> None:
        if entry["path"] in seen_paths:
            return
        seen_paths.add(entry["path"])
        found.append({**entry, "system": system})

    for src in UPDATE_SOURCES:
        for e in _walk_prefix(cfg, src["prefix"]):
            add(e, system=src["system"])

    generic_exts = UPDATE_EXTS + (".cia", ".vpk")
    queue: list[tuple[str, int]] = [("", 0)]
    seen: set[str] = set()
    while queue and len(found) < cap:
        path, depth = queue.pop(0)
        if path in seen:
            continue
        seen.add(path)
        try:
            entries = list_dir(cfg, path)
        except Exception:
            continue
        for e in entries:
            if e["is_dir"]:
                if depth < max_depth and e["path"] not in _SKIP_PATHS:
                    queue.append((e["path"], depth + 1))
            elif e["name"].lower().endswith(generic_exts) or (
                e["name"].lower().endswith(".zip") and "_update/" in e["path"]
            ):
                add({**e, "kind": "file"})
    found.sort(key=lambda f: f["path"])
    return found[:cap]


def fetch(cfg: SmbConfig, remote_path: str, dest: Path, timeout: int = 3600) -> int:
    remote_path = remote_path.strip("/")
    if not remote_path or ".." in Path(remote_path).parts or '"' in remote_path:
        raise ValueError("invalid remote path")
    parent = "/".join(remote_path.split("/")[:-1])
    name = remote_path.split("/")[-1]
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmds = f"cd {_q(parent)}; get {_q(name)} {_q(str(dest))}" if parent else f"get {_q(name)} {_q(str(dest))}"
    _smbclient(cfg, cmds, timeout=timeout)
    if not dest.exists():
        raise RuntimeError("smbclient get did not produce a local file")
    return dest.stat().st_size


def put(cfg: SmbConfig, local: Path, remote_path: str, timeout: int = 3600) -> None:
    """Upload a local file to the share, creating parent dirs as needed."""
    remote_path = remote_path.strip("/")
    if not remote_path or ".." in Path(remote_path).parts or '"' in remote_path:
        raise ValueError("invalid remote path")
    parts = remote_path.split("/")
    name, parent = parts[-1], "/".join(parts[:-1])
    cmds = []
    if parent:
        cur = ""
        for seg in parent.split("/"):
            cur = f"{cur}/{seg}" if cur else seg
            cmds.append(f"mkdir {_q(cur)}")  # errors ignored if it exists
        cmds.append(f"cd {_q(parent)}")
    cmds.append(f"put {_q(str(local))} {_q(name)}")
    _smbclient(cfg, "; ".join(cmds), timeout=timeout)
