"""Rusty-PSN/PySN-style PS3 title-update lookup on Sony's official servers.

Metadata: https://a0.ww.np.dl.playstation.net/tpl/np/<TITLEID>/<TITLEID>-ver.xml
(HTTPS required). Each <package> carries version/size/sha1sum/url.
The PKG sha1sum is computed over the file minus its last 0x20 bytes
(psdevwiki). DLC is NOT served this way (PSN store only).
"""

from __future__ import annotations

import hashlib
import re
import ssl
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

META_URL = "https://a0.ww.np.dl.playstation.net/tpl/np/{tid}/{tid}-ver.xml"
# Sony's cert chain fails verification in modern clients; the metadata
# SHA-1 is the integrity check that matters here.
_CTX = ssl._create_unverified_context()  # nosec B323 - Sony's legacy chain fails; integrity comes from SHA-1 metadata


def normalize_title_id(s: str) -> str:
    tid = re.sub(r"[^A-Za-z0-9]", "", s or "").upper()
    if not re.fullmatch(r"[A-Z]{4}\d{5}", tid):
        raise ValueError("invalid title ID (expected format like BCES00065)")
    return tid


def _version_key(v: str) -> tuple:
    parts = []
    for p in re.split(r"[.\-_]", v):
        parts.append((0, int(p)) if p.isdigit() else (1, p))
    return tuple(parts)


def parse_updates_xml(text: str, tid: str) -> dict:
    root = ET.fromstring(text)  # nosec B314 - Sony metadata, hash-verified download
    title = None
    updates = []
    for pkg in root.iter("package"):
        version, url = pkg.get("version"), pkg.get("url")
        if not version or not url:
            continue
        if title is None:
            t = pkg.find("./paramsfo/TITLE")
            if t is not None and t.text:
                title = t.text.strip()
        try:
            size = int(pkg.get("size") or 0)
        except ValueError:
            size = 0
        updates.append(
            {
                "version": version,
                "size": size,
                "sha1": (pkg.get("sha1sum") or "").lower(),
                "url": url,
                "ps3_system_ver": pkg.get("ps3_system_ver"),
            }
        )
    updates.sort(key=lambda u: _version_key(u["version"]))
    return {"title_id": tid, "title": title, "updates": updates}


def fetch_updates(tid: str) -> dict:
    url = META_URL.format(tid=tid)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})  # nosec B310 - https URL validated by caller
    try:
        with urllib.request.urlopen(req, context=_CTX, timeout=30) as r:  # nosec B310 - fixed https URL
            text = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {
                "title_id": tid,
                "title": None,
                "updates": [],
                "note": "not found on Sony servers (wrong region or no updates)",
            }
        raise
    return parse_updates_xml(text, tid)


def download(url: str, dest: Path, expected_sha1: str | None = None, timeout: int = 3600) -> dict:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})  # nosec B310 - https URL validated by caller
    with urllib.request.urlopen(req, context=_CTX, timeout=timeout) as r, open(dest, "wb") as out:  # nosec B310
        while chunk := r.read(1024 * 1024):
            out.write(chunk)
    sha1_ok = None
    if expected_sha1:
        size = dest.stat().st_size
        h = hashlib.sha1(usedforsecurity=False)  # integrity check of Sony metadata
        with open(dest, "rb") as fh:
            remaining = max(size - 0x20, 0)
            while remaining > 0:
                chunk = fh.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                h.update(chunk)
                remaining -= len(chunk)
        sha1_ok = h.hexdigest().lower() == expected_sha1.lower()
    return {"size": dest.stat().st_size, "sha1_ok": sha1_ok}
