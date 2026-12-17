"""Unit tests for Switch update/DLC helpers (pure stdlib, no SSH/network)."""

import hashlib
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import box_switch
import parsers


def make_pfs0(entries: dict[str, bytes]) -> bytes:
    names = list(entries)
    strtab = bytearray()
    str_offs = {}
    for name in names:
        str_offs[name] = len(strtab)
        strtab += name.encode() + b"\x00"
    header_size = 16 + len(names) * 24 + len(strtab)
    out = bytearray()
    out += b"PFS0"
    out += struct.pack("<III", len(names), len(strtab), 0)
    offset = 0
    for name in names:
        out += struct.pack("<QQII", offset, len(entries[name]), str_offs[name], 0)
        offset += len(entries[name])
    out += strtab
    assert len(out) == header_size
    for name in names:
        out += entries[name]
    return bytes(out)


def make_nup_package(title_id: int, version: int, kind: int, display: str = "") -> bytes:
    meta = b""
    if display:
        raw = display.encode()
        meta = struct.pack("<HHI", 4, 0, len(raw)) + raw
    toc_head = struct.pack("<IIQQQQQ", 0x01434F54, 1, 0, 0, 0, 0, 0)
    toc_size = 48 + 64
    meta_off = 128 + toc_size
    total = meta_off + len(meta)
    rec = (
        struct.pack(
            "<QIIIIBBHIQI",
            title_id,
            0,
            0xFFFFFFFF,
            0xFFFFFFFF,
            version,
            kind,
            0,
            0,
            0,
            meta_off if meta else 0,
            len(meta),
        )
        + b"\x00" * 20
    )
    toc = toc_head + rec
    assert len(toc) == toc_size
    header = (
        b"NUP\x01"
        + struct.pack("<HHQQ", 128, 1, 128, toc_size)
        + hashlib.sha256(toc).digest()
        + struct.pack("<QQII", meta_off, total, 1, 0)
        + b"\x00" * 48
    )
    assert len(header) == 128
    return header + toc + meta


class TestSwitchParsers(unittest.TestCase):
    def test_version_from_filename(self):
        self.assertEqual(
            parsers.switch_version_from_filename(
                "Mario Kart 8 Deluxe [0100152000022800][v1507328][US][Up v4.0.1].nsp"
            ),
            1507328,
        )
        self.assertEqual(parsers.switch_version_from_filename("no version.nsp"), 0)

    def test_display_version_and_kind(self):
        self.assertEqual(
            parsers.switch_display_version(
                "Mario Kart 8 Deluxe [0100152000022800][v1507328][US][Up v4.0.1].nsp"
            ),
            "v4.0.1",
        )
        self.assertEqual(
            parsers.switch_content_kind(
                "Mario Kart 8 Deluxe [Wave 1-6 DLC Unlocker][010015200002300x].nsp",
                "roms/switch_update/dlc/x.nsp",
            ),
            "dlc",
        )
        self.assertEqual(parsers.switch_content_kind("update.nsp", "switch_update/update/u.nsp"), "update")

    def test_nup_packages(self):
        blob = make_nup_package(0x0400C3F00006E000, 917504, 1, "14.0.0")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "game.nup"
            path.write_bytes(blob)
            got = parsers.nup_packages(path)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["title_id"], "0400C3F00006E000")
        self.assertEqual(got[0]["kind"], "update")
        self.assertEqual(got[0]["version"], 917504)
        self.assertEqual(got[0]["display_version"], "14.0.0")


class TestBoxSwitch(unittest.TestCase):
    def _container(self, root: Path) -> Path:
        blob = make_pfs0(
            {
                "001d8d5a7fe8d0cb.cnmt.nca": b"CNMTDATA1234",
                "abcd1234.nca": b"PAYLOAD" * 100,
                "01001520000228000000000000000004.tik": b"TIK",
                "01001520000228000000000000000004.cert": b"CERT",
            }
        )
        path = root / "Mario Kart [0100152000022800][v1507328][Up v4.0.1].nsp"
        path.write_bytes(blob)
        return path

    def test_check_install_and_skip(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container = self._container(root)
            target = root / "registered"
            target.mkdir()
            info = box_switch._check(str(container), str(target))
            self.assertFalse(info["installed"])
            self.assertEqual(info["total"], 4)
            self.assertEqual(info["missing"], 4)

            res = box_switch._install(str(container), str(target))
            self.assertEqual(res["status"], "installed-verified")
            self.assertEqual(res["copied_count"], 4)
            self.assertTrue(res["verified"])
            self.assertTrue((target / "abcd1234.nca").exists())

            again = box_switch._install(str(container), str(target))
            self.assertEqual(again["status"], "skipped-already-installed")
            self.assertEqual(again["copied_count"], 0)
            self.assertTrue(again["already_installed"])

    def test_check_finds_files_in_subdir(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            container = self._container(root)
            target = root / "registered"
            sub = target / "0100152000022800"
            sub.mkdir(parents=True)
            for name in (
                "001d8d5a7fe8d0cb.cnmt.nca",
                "abcd1234.nca",
                "01001520000228000000000000000004.tik",
                "01001520000228000000000000000004.cert",
            ):
                entry = next(e for e in parsers.parse_container(container) if Path(e.name).name == name)
                parsers.extract_entry(container, entry, sub / name)
            info = box_switch._check(str(container), str(target))
            self.assertTrue(info["installed"])

    def test_scan_folder_reports_installed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            folder = root / "switch_update" / "update"
            folder.mkdir(parents=True)
            container = self._container(folder)
            target = root / "registered"
            target.mkdir()
            before = box_switch._scan(str(root / "switch_update"), str(target))
            self.assertEqual(len(before["items"]), 1)
            self.assertFalse(before["items"][0]["installed"])
            self.assertEqual(before["items"][0]["version"], 1507328)
            box_switch._install(str(container), str(target))
            after = box_switch._scan(str(root / "switch_update"), str(target))
            self.assertTrue(after["items"][0]["installed"])
            self.assertEqual(after["nand"]["count"], 4)

    def test_cli_emits_json_on_error(self):
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as td:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = box_switch.main(["check", str(Path(td) / "missing.nsp"), td])
            self.assertEqual(rc, 1)
            self.assertIn("error", json.loads(buf.getvalue()))

    def test_info_returns_container_metadata_without_sha(self):
        with tempfile.TemporaryDirectory() as td:
            container = self._container(Path(td))
            got = box_switch._info(str(container))
            self.assertEqual(got["title_id"], "0100152000022800")
            self.assertEqual(got["version"], 1507328)
            self.assertEqual(got["nca_count"], 2)
            self.assertEqual(got["sha256"], "")
            json.dumps(got)


if __name__ == "__main__":
    unittest.main()
