#!/usr/bin/env python3
"""Remote helper for Switch update/DLC installs on the Batocera box.

Runs on the box (uploaded by batocera-control next to parsers.py) so large
containers are read and unpacked directly into the emulator's local user NAND
instead of being downloaded to the manager, extracted there and uploaded file
by file over SCP.

Subcommands (all print one JSON object):
  check   <container> <target_dir>
  install <container> <target_dir>
  scan    <folder> <target_dir> [--maxdepth N]
  nand    <target_dir>
  nup     <folder>

Pure stdlib; safe to run with the box's Python 3.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import parsers  # noqa: E402

SWITCH_EXTS = (".nsp", ".xci")
WANTED_EXTS = (".nca", ".tik", ".cert")


def _norm(name: str) -> str:
    return Path(name).name.lower()


def _target_index(target: str) -> dict[str, list[tuple[str, int]]]:
    root = Path(target)
    if not root.is_dir():
        raise ValueError(f"target directory not found: {target}")
    index: dict[str, list[tuple[str, int]]] = {}
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            path = os.path.join(dirpath, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            index.setdefault(_norm(name), []).append((path, size))
    return index


def _wanted(entries: list[parsers.ContainerEntry]) -> list[parsers.ContainerEntry]:
    return [e for e in entries if e.name.lower().endswith(WANTED_EXTS)]


def _present(index: dict[str, list[tuple[str, int]]], name: str, size: int) -> bool:
    return any(sz == size for _path, sz in index.get(_norm(name), []))


def _container_info(path: str | Path, index: dict[str, list[tuple[str, int]]] | None) -> dict:
    path = Path(path)
    filename = path.name
    info: dict = {
        "name": filename,
        "path": str(path),
        "title_id": parsers.title_id_from_filename(filename) or "",
        "version": parsers.switch_version_from_filename(filename),
        "display_version": parsers.switch_display_version(filename),
        "kind": parsers.switch_content_kind(filename, str(path)),
        "total": 0,
        "present": 0,
        "missing": 0,
        "installed": False,
        "error": "",
    }
    try:
        entries = parsers.parse_container(path)
    except Exception as exc:
        info["error"] = str(exc)[:240]
        return info
    wanted = _wanted(entries)
    info["total"] = len(wanted)
    if not info["title_id"]:
        info["title_id"] = parsers.title_id_from_cnmt(entries) or ""
    if index is None:
        return info
    present = sum(1 for e in wanted if _present(index, e.name, e.size))
    info["present"] = present
    info["missing"] = len(wanted) - present
    info["installed"] = bool(wanted) and present == len(wanted)
    return info


def _check(container: str, target: str, index: dict | None = None) -> dict:
    if index is None:
        index = _target_index(target)
    info = _container_info(container, index)
    if info["error"]:
        raise ValueError(info["error"])
    if info["total"] == 0:
        raise ValueError("container has no .nca/.tik/.cert entries (not an update/DLC?)")
    info["reason"] = (
        "all files already present in the emulator NAND (identical)"
        if info["installed"]
        else f"{info['missing']} of {info['total']} files missing from the emulator NAND"
    )
    return info


def _install(container: str, target: str) -> dict:
    index = _target_index(target)
    info = _check(container, target, index)
    entries = _wanted(parsers.parse_container(container))
    copied: list[dict] = []
    skipped: list[str] = []
    remote_files: list[dict] = []
    for entry in entries:
        name = Path(entry.name).name
        dest = os.path.join(target, name)
        existing = index.get(_norm(name), [])
        pre_existing = bool(existing)
        if _present(index, name, entry.size):
            skipped.append(name)
            continue
        tmp = os.path.join(target, f".bc-tmp-{os.getpid()}-{name}")
        try:
            parsers.extract_entry(container, entry, tmp)
            if os.path.getsize(tmp) != entry.size:
                raise IOError(f"short write for {name}")
            os.chmod(tmp, 0o644)
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        copied.append({"name": name, "size": entry.size, "pre_existing": pre_existing})
        remote_files.append({"path": dest, "pre_existing": pre_existing})
        index.setdefault(_norm(name), []).append((dest, entry.size))
    # Re-read the target tree to confirm every wanted entry was written.
    verify_index = _target_index(target)
    verified = all(_present(verify_index, e.name, e.size) for e in entries)
    status = "skipped-already-installed" if not copied else ("installed-verified" if verified else "failed")
    if not verified:
        raise ValueError(f"verification failed: not every file from {Path(container).name} is in {target}")
    result = dict(info)
    result.update(
        {
            "status": status,
            "installed": True,
            "already_installed": not copied,
            "copied": copied,
            "skipped": skipped,
            "copied_count": len(copied),
            "skipped_count": len(skipped),
            "bytes_copied": sum(c["size"] for c in copied),
            "remote_files": remote_files,
            "verified": True,
            "target": target,
        }
    )
    return result


def _iter_files(root: str, exts: tuple[str, ...], maxdepth: int) -> list[Path]:
    base = Path(root)
    if not base.is_dir():
        return []
    out: list[Path] = []
    for dirpath, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        rel_dir = Path(dirpath).relative_to(base)
        depth = 0 if str(rel_dir) == "." else len(rel_dir.parts)
        if depth >= maxdepth:
            dirs[:] = []
        for name in sorted(files):
            if name.startswith(".") or not name.lower().endswith(exts):
                continue
            rel_parts = (rel_dir / name).parts if str(rel_dir) != "." else (name,)
            if len(rel_parts) <= maxdepth:
                out.append(Path(dirpath) / name)
    return out


def _scan(folder: str, target: str, maxdepth: int = 2) -> dict:
    index = _target_index(target)
    items = []
    files = _iter_files(folder, SWITCH_EXTS, maxdepth)
    for path in files:
        items.append(_container_info(path, index))
    total_bytes = sum(size for pairs in index.values() for _p, size in pairs)
    return {
        "folder": folder,
        "target": target,
        "items": items,
        "nand": {"count": sum(len(v) for v in index.values()), "bytes": total_bytes},
    }


def _info(container: str) -> dict:
    path = Path(container)
    entries = parsers.parse_container(path)
    wanted = _wanted(entries)
    info = _container_info(path, None)
    info.update(
        {
            "size": path.stat().st_size,
            "entries": len(entries),
            "nca_count": sum(1 for e in entries if e.name.lower().endswith(".nca")),
            "sample": [e.name for e in entries[:8]],
            "content_kind": parsers.switch_content_kind(path.name, str(path)),
            "sha256": "",
            "remote_src": str(path),
            "wanted": len(wanted),
        }
    )
    return info


def _nand(target: str) -> dict:
    index = _target_index(target)
    total_bytes = sum(size for pairs in index.values() for _p, size in pairs)
    return {
        "target": target,
        "count": sum(len(v) for v in index.values()),
        "bytes": total_bytes,
        "files": {name: sorted({sz for _p, sz in pairs}) for name, pairs in index.items()},
    }


def _nup(folder: str) -> dict:
    games = []
    for path in _iter_files(folder, (".nup",), 1):
        item = {
            "name": path.name,
            "path": str(path),
            "size": path.stat().st_size,
            "title_id": parsers.title_id_from_filename(path.name) or "",
            "packages": [],
            "error": "",
        }
        try:
            item["packages"] = parsers.nup_packages(path)
        except Exception as exc:
            item["error"] = str(exc)[:240]
        games.append(item)
    return {"folder": folder, "games": games}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("check", "install"):
        p = sub.add_parser(name)
        p.add_argument("container")
        p.add_argument("target")
    p_scan = sub.add_parser("scan")
    p_scan.add_argument("folder")
    p_scan.add_argument("target")
    p_scan.add_argument("--maxdepth", type=int, default=2)
    p_nand = sub.add_parser("nand")
    p_nand.add_argument("target")
    p_nup = sub.add_parser("nup")
    p_nup.add_argument("folder")
    p_info = sub.add_parser("info")
    p_info.add_argument("container")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "check":
            result = _check(args.container, args.target)
        elif args.cmd == "install":
            result = _install(args.container, args.target)
        elif args.cmd == "scan":
            result = _scan(args.folder, args.target, args.maxdepth)
        elif args.cmd == "nand":
            result = _nand(args.target)
        elif args.cmd == "info":
            result = _info(args.container)
        else:
            result = _nup(args.folder)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"error": str(exc)[:500]}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
