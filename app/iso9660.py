"""Minimal read-only ISO9660/Joliet walker (stdlib only).

Used to read PS3_GAME/PARAM.SFO out of a game .iso on the box, so the
Updates screen can show a real Title ID for discs the Batocera-side
games.yml doesn't know about. Deliberately tiny: parses the Primary/Supplementary
Volume Descriptors at 16*2048, walks directory records, no Rock Ridge, no UDF.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

SECTOR = 2048


@dataclass
class IsoEntry:
    name: str
    is_dir: bool
    lba: int
    size: int


def _read_sector(f, lba: int) -> bytes:
    f.seek(lba * SECTOR)
    return f.read(SECTOR)


def _parse_vd(f, lba: int) -> tuple[str, int, int] | None:
    """Return (type, root_lba, root_size) for a volume descriptor."""
    sec = _read_sector(f, lba)
    if sec[1:6] != b"CD001":
        return None
    vtype = sec[0]
    if vtype not in (1, 2):  # primary or supplementary (Joliet)
        return vtype, 0, 0  # type 255 = terminator
    root = sec[156 : 156 + 34]
    root_lba = struct.unpack("<I", root[2:6])[0]
    root_size = struct.unpack("<I", root[10:14])[0]
    return vtype, root_lba, root_size


def list_dir(f, lba: int, size: int) -> list[IsoEntry]:
    entries: list[IsoEntry] = []
    f.seek(lba * SECTOR)
    data = f.read(size)
    pos = 0
    while pos < len(data):
        length = data[pos]
        if length == 0:
            pos = (pos // SECTOR + 1) * SECTOR
            continue
        rec = data[pos : pos + length]
        if len(rec) < 33:
            break
        ext_lba = struct.unpack("<I", rec[2:6])[0]
        ext_size = struct.unpack("<I", rec[10:14])[0]
        flags = rec[25]
        name_len = rec[32]
        raw = rec[33 : 33 + name_len]
        if name_len == 1 and raw in (b"\x00", b"\x01"):
            pos += length
            continue  # "." / ".."
        if b"\x00" in raw:
            name = raw.decode("utf-16-be", "replace")
        else:
            name = raw.decode("ascii", "replace")
        name = name.split(";")[0]
        entries.append(IsoEntry(name, bool(flags & 0x02), ext_lba, ext_size))
        pos += length
    return entries


def _root(f) -> tuple[int, int, int] | None:
    """(vd_type, lba, size) of the directory we walk (Joliet if present)."""
    primary = None
    joliet = None
    for lba in range(16, 32):
        res = _parse_vd(f, lba)
        if res is None:
            continue
        vtype, rlba, rsize = res
        if vtype == 255:
            break
        if vtype == 1:
            primary = (1, rlba, rsize)
        elif vtype == 2:
            joliet = (2, rlba, rsize)
    return joliet or primary


def read_file(f, path_parts: list[str]) -> bytes | None:
    root = _root(f)
    if not root:
        return None
    _, lba, size = root
    for i, part in enumerate(path_parts):
        found = None
        for e in list_dir(f, lba, size):
            if e.name.upper() == part.upper():
                found = e
                break
        if not found:
            return None
        lba, size = found.lba, found.size
    f.seek(lba * SECTOR)
    return f.read(size)
