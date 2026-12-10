"""SMB source for user-provided update/DLC files.

The files live on a Samba share (by default the Batocera box's own guest
share `share`, which also serves the Talos-backed roms/ tree). Uses the
system `smbclient` binary; passwords go through a temporary authfile
(0700 dir), never argv.

Layout discovered on the user's share:
  roms/switch_update/update/*.nsp
  roms/switch_update/dlc/*.nsp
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

# Directories never descended during scan (game roms, saves, bios and
# emulator config trees are large and are not update/DLC sources).
_SKIP_PATHS = {
    "roms/switch", "system", "bios", "saves", "screenshots", "themes",
    "decorations", "music", "recordings", "kodi", "tmpf",
}


@dataclass
class SmbConfig:
    host: str = ""
    share: str = "share"
    user: str = ""       # empty = guest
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
        entries.append({"name": name, "is_dir": m.group(2) == "D",
                        "size": int(m.group(3))})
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
    return entries


def scan(cfg: SmbConfig, max_depth: int = 4, cap: int = 300) -> list[dict]:
    """Auto-discovery: walk the share (bounded) collecting update/DLC files."""
    found: list[dict] = []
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
            elif e["name"].lower().endswith(UPDATE_EXTS):
                found.append({"path": e["path"], "size": e["size"],
                              "name": e["name"]})
    found.sort(key=lambda f: f["path"])
    return found


def fetch(cfg: SmbConfig, remote_path: str, dest: Path, timeout: int = 3600) -> int:
    """Download one SMB file to a local staging path. Returns size copied."""
    remote_path = remote_path.strip("/")
    if not remote_path or ".." in Path(remote_path).parts or '"' in remote_path:
        raise ValueError("invalid remote path")
    parent = "/".join(remote_path.split("/")[:-1])
    name = remote_path.split("/")[-1]
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmds = (f"cd {_q(parent)}; get {_q(name)} {_q(str(dest))}" if parent
            else f"get {_q(name)} {_q(str(dest))}")
    _smbclient(cfg, cmds, timeout=timeout)
    if not dest.exists():
        raise RuntimeError("smbclient get did not produce a local file")
    return dest.stat().st_size
