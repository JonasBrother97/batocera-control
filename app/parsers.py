"""Pure-stdlib parsers for game update/DLC containers and metadata.

- PS3 PKG: extract content/title ID by scanning the header for a
  [A-Z]{4}[0-9]{5} title ID (e.g. BLES80636, NPUA80636).
- Switch NSP (PFS0) / XCI (HFS0): list and extract .nca entries.
  Layout per hactool (SciresM):
    header 16B: magic, num_files, string_table_size, reserved
    entries: PFS0 24B each (offset u64, size u64, string_offset u32,
             reserved u32); HFS0 64B each (offset, size,
             string_offset, hashed_size, reserved u64, hash[32])
    string table right after the entries; names are NUL-terminated
    strings addressed by string_offset.
    data starts at 16 + num*entry_size + string_table_size.
- PARAM.SFO: minimal reader for TITLE_ID / TITLE / APP_VER / VERSION.
"""

from __future__ import annotations

import re
import struct
from pathlib import Path

TITLE_ID_RE = re.compile(r"(?<![A-Z0-9])[A-Z]{4}\d{5}(?!\d)")
NSP_TITLE_RE = re.compile(r"\b(0[0-9A-Fa-f]{15})\b")

# Batocera emulationstation Settings.cpp defaults (v44). Missing keys in
# es_settings.cfg must fall back to these values, not blindly to false.
SCRAPER_BOOLS = {
    "names": ("ScrapeNames", True),
    "descriptions": ("ScrapeDescription", True),
    "overwrite_media": ("ScrapeOverWrite", True),
    "videos": ("ScrapeVideos", False),
    "ratings": ("ScrapeRatings", True),
    "fanart": ("ScrapeFanart", False),
    "manual": ("ScrapeManual", False),
    "pad_to_key": ("ScrapePadToKey", True),
    "short_name": ("ScrapeShortTitle", False),
    "bezel": ("ScrapeBezel", False),
    "box_back": ("ScrapeBoxBack", False),
    "map": ("ScrapeMap", False),
}


# ---------------------------------------------------------------- PS3 PKG
def pkg_title_id(data_head: bytes, filename: str = "") -> str | None:
    """Find a PS3 title ID like BLES80636 in PKG header bytes or filename."""
    m = TITLE_ID_RE.search(filename)
    if m:
        return m.group(0)
    for m in TITLE_ID_RE.finditer(data_head.decode("latin1", "ignore")):
        return m.group(0)
    return None


def looks_like_pkg(head: bytes) -> bool:
    return head[:4] == b"\x7fPKG"


# ---------------------------------------------------------------- PFS0/HFS0
class ContainerEntry:
    def __init__(self, name: str, offset: int, size: int):
        self.name = name
        self.offset = offset
        self.size = size

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return f"ContainerEntry({self.name!r}, @{self.offset}, {self.size})"


def _cstr(table: bytes, offset: int) -> str:
    end = table.find(b"\x00", offset)
    if end < 0:
        end = len(table)
    return table[offset:end].decode("utf-8", "replace")


def _parse_pfs0_header(f) -> list[ContainerEntry]:
    f.seek(0)
    if f.read(4) != b"PFS0":
        raise ValueError("not a PFS0 container")
    num, strtab_size = struct.unpack("<II", f.read(8))
    f.read(4)  # reserved
    raw = []
    for _ in range(num):
        offset, size = struct.unpack("<QQ", f.read(16))
        str_off, _reserved = struct.unpack("<II", f.read(8))
        raw.append((offset, size, str_off))
    strtab = f.read(strtab_size)
    header_size = 16 + num * 24 + strtab_size
    return [ContainerEntry(_cstr(strtab, so), header_size + off, size) for off, size, so in raw]


def _parse_hfs0_at(f, base: int) -> tuple[list[ContainerEntry], int]:
    f.seek(base)
    if f.read(4) != b"HFS0":
        raise ValueError("not an HFS0 header")
    num, strtab_size = struct.unpack("<II", f.read(8))
    f.read(4)  # reserved
    raw = []
    for _ in range(num):
        offset, size = struct.unpack("<QQ", f.read(16))
        str_off = struct.unpack("<I", f.read(4))[0]
        f.read(4 + 8 + 32)  # hashed_size, reserved, hash[32]
        raw.append((offset, size, str_off))
    strtab = f.read(strtab_size)
    header_size = 16 + num * 64 + strtab_size
    entries = [ContainerEntry(_cstr(strtab, so), base + header_size + off, size) for off, size, so in raw]
    return entries, header_size


def parse_container(path: str | Path) -> list[ContainerEntry]:
    """List entries of an .nsp (PFS0) or .xci (HFS0) file."""
    path = Path(path)
    with open(path, "rb") as f:
        magic = f.read(4)
        if magic == b"PFS0":
            f.seek(0)
            return _parse_pfs0_header(f)
        if magic == b"HFS0":
            f.seek(0)
            partitions, _ = _parse_hfs0_at(f, 0)
            entries: list[ContainerEntry] = []
            for part in partitions:
                if not part.name.endswith(".hfs0"):
                    continue
                sub, _ = _parse_hfs0_at(f, part.offset)
                entries.extend(sub)
            return entries
    raise ValueError("unsupported container (expected PFS0 .nsp or HFS0 .xci)")


def extract_entry(path: str | Path, entry: ContainerEntry, dest: str | Path) -> Path:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    remaining = entry.size
    with open(path, "rb") as src, open(dest, "wb") as out:
        src.seek(entry.offset)
        while remaining > 0:
            chunk = src.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            out.write(chunk)
            remaining -= len(chunk)
    return dest


def title_id_from_filename(filename: str) -> str | None:
    m = NSP_TITLE_RE.search(filename)
    return m.group(1).upper() if m else None


def title_id_from_cnmt(entries: list[ContainerEntry]) -> str | None:
    """CNMT NCA filenames are '<titleid>.cnmt.nca' in decrypted dumps/registered dirs."""
    for e in entries:
        m = re.match(r"([0-9A-Fa-f]{16})\.cnmt\.nca$", e.name)
        if m:
            return m.group(1).upper()
    return None


# ---------------------------------------------------------------- PARAM.SFO
def parse_sfo(data: bytes) -> dict[str, str]:
    """Minimal PARAM.SFO reader returning string values (TITLE_ID, TITLE...)."""
    if len(data) < 20 or data[:4] != b"\x00PSF":
        raise ValueError("not a PARAM.SFO")
    _ver, key_off, data_off, count, _reserved = struct.unpack("<IIIHH", data[4:20])
    out: dict[str, str] = {}
    for i in range(count):
        idx = 20 + i * 16
        if idx + 16 > len(data):
            break
        # Index entry: u16 key_offset, u16 data_fmt, u32 data_len, u32 data_max, u32 data_offset
        key_rel, fmt, vlen = struct.unpack("<HHI", data[idx : idx + 8])
        data_rel = struct.unpack("<I", data[idx + 12 : idx + 16])[0]
        k_start = key_off + key_rel
        k_end = data.find(b"\x00", k_start)
        if k_end < 0:
            continue
        key = data[k_start:k_end].decode("utf-8", "replace")
        v_start = data_off + data_rel
        raw = data[v_start : v_start + vlen]
        if fmt in (0x0200, 0x0204):  # UTF-8 (with/without NUL padding)
            out[key] = raw.rstrip(b"\x00").decode("utf-8", "replace")
        elif fmt == 0x0004 and len(raw) >= 4:  # u32 LE
            out[key] = str(struct.unpack("<I", raw[:4])[0])
    return out
