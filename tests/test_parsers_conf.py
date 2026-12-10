"""Unit tests for pure parsers/conf editing (no SSH, no network)."""
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

import conf as conf_mod
import parsers


def make_pfs0(entries: dict[str, bytes]) -> bytes:
    names = list(entries)
    header_size = 16
    for name in names:
        header_size += 24 + ((len(name) + 1 + 3) & ~3)
    out = bytearray()
    out += b"PFS0"
    out += struct.pack("<II", len(names), header_size)
    out += struct.pack("<I", 0)
    offset = 0
    blobs = []
    for name in names:
        data = entries[name]
        out += struct.pack("<QQII", offset, len(data), 0, 0)
        nb = name.encode() + b"\x00"
        nb += b"\x00" * ((4 - (24 + len(nb)) % 4) % 4)
        out += nb
        blobs.append(data)
        offset += len(data)
    assert len(out) == header_size, (len(out), header_size)
    for data in blobs:
        out += data
    return bytes(out)


def make_sfo(pairs: dict[str, str]) -> bytes:
    keys = sorted(pairs)
    key_start = 20 + 16 * len(keys)
    data_start = key_start + sum(len(k) + 1 for k in keys)
    # pad key table to 4
    while data_start % 4:
        data_start += 1
    index = bytearray()
    key_table = bytearray()
    data_table = bytearray()
    cur = 0
    for k in keys:
        v = pairs[k].encode() + b"\x00"
        key_rel = len(key_table)
        index += struct.pack("<HHIII", key_rel, 0x0404, len(v), len(v), cur)
        key_table += k.encode() + b"\x00"
        data_table += v
        cur += len(v)
    header = struct.pack("<4sIIIHH", b"\x00PSF", 0x00000101, key_start, data_start, len(keys), 0)
    assert len(header) == 20
    blob = bytearray(header + index + key_table)
    blob += b"\x00" * (data_start - len(blob))
    blob += data_table
    return bytes(blob)


class TestParsers(unittest.TestCase):
    def test_pkg_title_from_content_id(self):
        head = b"\x7fPKG" + b"\x00" * 40 + b"UP9000-NPUA80636_00-0000000000000000" + b"\x00" * 32
        self.assertEqual(parsers.pkg_title_id(head), "NPUA80636")

    def test_pkg_title_from_filename(self):
        self.assertEqual(parsers.pkg_title_id(b"", "game [BLES01979].pkg"), "BLES01979")

    def test_pfs0_roundtrip(self):
        blob = make_pfs0({
            "001d8d5a7fe8d0cb.cnmt.nca": b"CNMTDATA1234",
            "abcd1234.nca": b"\x00\x01\x02\x03" * 100,
        })
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "update.nsp"
            p.write_bytes(blob)
            entries = parsers.parse_container(p)
            self.assertEqual([e.name for e in entries],
                             ["001d8d5a7fe8d0cb.cnmt.nca", "abcd1234.nca"])
            self.assertEqual(parsers.title_id_from_cnmt(entries), "001D8D5A7FE8D0CB")
            dest = parsers.extract_entry(p, entries[1], Path(td) / "out.nca")
            self.assertEqual(dest.read_bytes(), b"\x00\x01\x02\x03" * 100)

    def test_title_from_filename_uppercase(self):
        self.assertEqual(
            parsers.title_id_from_filename("Mario Kart 8 Deluxe [0100152000022000][v0].nsp"),
            "0100152000022000")

    def test_sfo(self):
        blob = make_sfo({"TITLE_ID": "BLES80636", "TITLE": "Test Game", "APP_VER": "1.05"})
        got = parsers.parse_sfo(blob)
        self.assertEqual(got["TITLE_ID"], "BLES80636")
        self.assertEqual(got["TITLE"], "Test Game")
        self.assertEqual(got["APP_VER"], "1.05")


class TestConf(unittest.TestCase):
    SAMPLE = "\n".join([
        "#global.videomode=CEA 4 HDMI",
        "global.videooutput=HDMI-A-1",
        "global.retroachievements.password=supersecret",
        "system.language=en_US",
        "wifi.key=hunter2",
        "#snes.core=snes9x_next",
    ]) + "\n"

    def test_get_and_set(self):
        cf = conf_mod.ConfFile(self.SAMPLE)
        self.assertIsNone(cf.get("global.videomode"))  # commented only
        cf.set("global.videomode", "CEA 4 HDMI")
        self.assertEqual(cf.get("global.videomode"), "CEA 4 HDMI")
        cf.set("global.videomode", None)
        self.assertIsNone(cf.get("global.videomode"))

    def test_redaction(self):
        cf = conf_mod.ConfFile(self.SAMPLE)
        view = cf.public_view()
        self.assertEqual(view["global.retroachievements.password"]["value"], conf_mod.REDACTED)
        self.assertEqual(view["wifi.key"]["value"], conf_mod.REDACTED)
        self.assertEqual(view["system.language"]["value"], "en_US")
        self.assertNotIn("supersecret", repr(view))
        self.assertNotIn("hunter2", repr(view))

    def test_editable_allowlist(self):
        systems = {"snes", "ps3", "switch"}
        self.assertTrue(conf_mod.is_editable("global.ratio", systems))
        self.assertTrue(conf_mod.is_editable("snes.core", systems))
        self.assertFalse(conf_mod.is_editable("global.retroachievements.password", systems))
        self.assertFalse(conf_mod.is_editable("wifi.key", systems))
        self.assertFalse(conf_mod.is_editable("evil.key.loot", systems))

    def test_diff_ignores_secrets(self):
        a = conf_mod.ConfFile(self.SAMPLE)
        b = conf_mod.ConfFile(self.SAMPLE.replace("en_US", "pt_BR"))
        diff = a.diff(b)
        self.assertEqual(diff, [{"key": "system.language", "from": "en_US", "to": "pt_BR"}])


if __name__ == "__main__":
    unittest.main()
