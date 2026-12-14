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
    """Build a spec-layout PFS0: 16B header, 24B entries, string table, data."""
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
    assert len(out) == header_size - len(strtab)
    out += strtab
    assert len(out) == header_size
    for name in names:
        out += entries[name]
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
        index += struct.pack("<HHIII", key_rel, 0x0204, len(v), len(v), cur)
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
        blob = make_pfs0(
            {
                "001d8d5a7fe8d0cb.cnmt.nca": b"CNMTDATA1234",
                "abcd1234.nca": b"\x00\x01\x02\x03" * 100,
            }
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "update.nsp"
            p.write_bytes(blob)
            entries = parsers.parse_container(p)
            self.assertEqual([e.name for e in entries], ["001d8d5a7fe8d0cb.cnmt.nca", "abcd1234.nca"])
            self.assertEqual(parsers.title_id_from_cnmt(entries), "001D8D5A7FE8D0CB")
            dest = parsers.extract_entry(p, entries[1], Path(td) / "out.nca")
            self.assertEqual(dest.read_bytes(), b"\x00\x01\x02\x03" * 100)

    def test_title_from_filename_uppercase(self):
        self.assertEqual(
            parsers.title_id_from_filename("Mario Kart 8 Deluxe [0100152000022000][v0].nsp"),
            "0100152000022000",
        )

    def test_scraper_bool_defaults_match_batocera(self):
        # Batocera 44 emulationstation Settings.cpp defaults for absent keys.
        defaults = {field: default for field, (_key, default) in parsers.SCRAPER_BOOLS.items()}
        self.assertTrue(defaults["names"])
        self.assertTrue(defaults["descriptions"])
        self.assertTrue(defaults["ratings"])
        self.assertTrue(defaults["overwrite_media"])
        self.assertTrue(defaults["pad_to_key"])
        self.assertFalse(defaults["videos"])
        self.assertFalse(defaults["short_name"])
        self.assertFalse(defaults["fanart"])
        self.assertEqual(parsers.SCRAPER_BOOLS["names"][0], "ScrapeNames")
        self.assertEqual(parsers.SCRAPER_BOOLS["ratings"][0], "ScrapeRatings")

    def test_sfo(self):
        blob = make_sfo({"TITLE_ID": "BLES80636", "TITLE": "Test Game", "APP_VER": "1.05"})
        got = parsers.parse_sfo(blob)
        self.assertEqual(got["TITLE_ID"], "BLES80636")
        self.assertEqual(got["TITLE"], "Test Game")
        self.assertEqual(got["APP_VER"], "1.05")


class TestConf(unittest.TestCase):
    SAMPLE = (
        "\n".join(
            [
                "#global.videomode=CEA 4 HDMI",
                "global.videooutput=HDMI-A-1",
                "global.retroachievements.password=supersecret",
                "system.language=en_US",
                "wifi.key=hunter2",
                "#snes.core=snes9x_next",
            ]
        )
        + "\n"
    )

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


class TestStore(unittest.TestCase):
    def test_find_by_sha(self):
        import tempfile as _tf

        from store import Store

        with _tf.TemporaryDirectory() as td:
            s = Store(Path(td) / "ledger.sqlite")
            rid = s.add_install(
                platform="switch-eden",
                title_id="0100",
                filename="x.nsp",
                sha256="abc123",
                size=10,
                status="copied-unverified",
            )
            got = s.find_by_sha("switch-eden", "abc123")
            self.assertIsNotNone(got)
            self.assertEqual(got["id"], rid)
            self.assertIsNone(s.find_by_sha("rpcs3", "abc123"))
            self.assertIsNone(s.find_by_sha("switch-eden", "nope"))


class TestPsnUpdates(unittest.TestCase):
    SAMPLE = """<?xml version='1.0' encoding='UTF-8'?>
<titlepatch status="alive" titleid="BLUS30145"><tag name="BLUS30145_T0" popup="true" signoff="true"><package version="01.01" size="22058464" sha1sum="db80c276f444fc695980214933111ef33abf9f44" url="http://b0.ww.np.dl.playstation.net/tppkg/np/BLUS30145/BLUS30145_T0/9c390567a1929816/UP0002-BLUS30145_00-PROTOPATCH000001-A0101-V0100-PE.pkg" ps3_system_ver="02.5000"><paramsfo><TITLE>[PROTOTYPE]</TITLE></paramsfo></package></tag></titlepatch>"""

    def test_parse(self):
        import psn_updates

        got = psn_updates.parse_updates_xml(self.SAMPLE, "BLUS30145")
        self.assertEqual(got["title"], "[PROTOTYPE]")
        self.assertEqual(len(got["updates"]), 1)
        u = got["updates"][0]
        self.assertEqual(u["version"], "01.01")
        self.assertEqual(u["size"], 22058464)
        self.assertTrue(u["url"].endswith(".pkg"))

    def test_normalize(self):
        import psn_updates

        self.assertEqual(psn_updates.normalize_title_id("bces-00065"), "BCES00065")
        with self.assertRaises(ValueError):
            psn_updates.normalize_title_id("nope")


class TestExtras(unittest.TestCase):
    def test_parse_pacman_q(self):
        import extras

        got = extras.parse_pacman_q("batocera 44.0-1\neden-emu 1.0-2\n")
        self.assertEqual(
            got, [{"name": "batocera", "version": "44.0-1"}, {"name": "eden-emu", "version": "1.0-2"}]
        )

    def test_parse_store_list(self):
        import extras

        got = extras.parse_store_list("Available packages:\nclonehero\nzaparoo-core\nclonehero\n")
        self.assertEqual(got, ["clonehero", "zaparoo-core"])

    def test_parse_store_xml_real_format(self):
        import extras

        xml = """<?xml version="1.0" encoding="UTF-8" ?>
<packages>
  <package><name>bezel-helmet-cropped</name><repository>batocera</repository>
  <available_version>1.0.0-1</available_version><description>Helmet bezel</description>
  <download_size>1234</download_size><installed_size>5678</installed_size>
  <status>none</status><group>sys-bezels</group></package>
  <package><name>zaparoo-core</name><available_version>2.0-1</available_version>
  <installed_version>2.0-1</installed_version><description>NFC</description>
  <download_size>9999</download_size><status>installed</status><group>SYS</group></package>
</packages>"""
        got = extras.parse_store_xml(xml)
        self.assertEqual(len(got), 2)
        self.assertEqual(got[0]["name"], "bezel-helmet-cropped")
        self.assertEqual(got[0]["download_size"], 1234)
        self.assertEqual(got[1]["status"], "installed")
        repos = extras.parse_repositories_xml(
            '<repositories><repository name="batocera" server="https://store.batocera.org/" /></repositories>'
        )
        self.assertEqual(repos, [{"name": "batocera", "server": "https://store.batocera.org/"}])

    def test_slug_and_appimage_filename(self):
        import extras

        self.assertEqual(extras.slugify_app_name("My Cool Emu!"), "my-cool-emu")
        self.assertEqual(extras.slugify_app_name("!!!"), "")
        self.assertTrue(extras.valid_appimage_filename("Chiaki-v1.5.AppImage"))
        self.assertFalse(extras.valid_appimage_filename("setup.exe"))
        dest, launcher = extras.appimage_paths("chiaki", "/x/Chiaki.AppImage")
        self.assertEqual(dest, "/userdata/system/chiaki/appimages/Chiaki.AppImage")
        self.assertEqual(launcher, "/userdata/roms/ports/chiaki.sh")

    def test_preset_registry(self):
        import extras

        slugs = [p["slug"] for p in extras.PRESET_APPIMAGES]
        self.assertIn("lichii", slugs)
        for p in extras.PRESET_APPIMAGES:
            self.assertTrue(p["url"].startswith("https://"))
            self.assertTrue(extras.valid_appimage_filename(p["url"]))
            self.assertEqual(len(p["sha256"]), 64)

    def test_parse_github_latest(self):
        import extras

        data = {
            "tag_name": "build-650",
            "assets": [
                {
                    "name": "lichii-linux-x86_64.AppImage",
                    "browser_download_url": "https://x/std.AppImage",
                    "digest": "sha256:aaa",
                    "size": 1,
                },
                {
                    "name": "lichii-linux-x86_64-pgo.AppImage",
                    "browser_download_url": "https://x/pgo.AppImage",
                    "digest": "sha256:bbb",
                    "size": 2,
                },
            ],
        }
        got = extras.parse_github_latest(data, "lichii-linux-x86_64-pgo.AppImage")
        self.assertEqual(got["tag"], "build-650")
        self.assertEqual(got["asset"]["sha256"], "bbb")
        self.assertEqual(got["asset"]["url"], "https://x/pgo.AppImage")
        missing = extras.parse_github_latest(data, "nope.AppImage")
        self.assertIsNone(missing["asset"])

    def test_pretty_rom_name(self):
        import extras

        self.assertEqual(
            extras.pretty_rom_name("Uncharted - Drake's Fortune (USA) (En,Fr,De,Es,It)"),
            "Uncharted - Drake's Fortune (USA)",
        )
        self.assertEqual(extras.pretty_rom_name("God of War III (USA) (v02.00)"), "God of War III (USA)")
        self.assertEqual(
            extras.pretty_rom_name("Last of Us, The (USA) (En,Fr,Es,Pt).iso"), "Last of Us, The (USA)"
        )
        self.assertEqual(
            extras.pretty_rom_name("Uncharted - Drakes Fortune (USA) (EnFrDeEsItNlPtSvNoDaFi)"),
            "Uncharted - Drakes Fortune (USA)",
        )

    def test_parse_games_yml(self):
        import extras

        text = (
            "BCUS98103: /userdata/roms/ps3/Uncharted - Drakes Fortune (USA) (EnFrDeEsItNlPtSvNoDaFi)/Uncharted - Drake's Fortune (USA) (En,Fr,De,Es,It,Nl,Pt,Sv,No,Da,Fi).iso\n"
            'BLUS30682: "/userdata/roms/ps3/Grand Theft Auto IV & Episodes from Liberty City (USA, Asia) (En,Fr,De,Es,It).iso"\n'
            "BCES00065: /userdata/roms/ps3/Uncharted - Drakes Fortune (Europe) (EnFrDeEsIt)/x.iso\n"
        )
        got = extras.parse_games_yml(text)
        # Uncharted core is ambiguous (US+EU serials) -> dropped, GTA IV kept.
        self.assertNotIn("uncharted drakes fortune", got)
        self.assertEqual(got["grand theft auto iv episodes from liberty city"], "BLUS30682")
        self.assertEqual(
            extras.core_game_name("Uncharted - Drake's Fortune (USA) (En,Fr,De)"), "uncharted drakes fortune"
        )

    def test_per_game_keys(self):
        systems = {"gba", "ps3", "snes"}
        self.assertTrue(conf_mod.is_editable('gba["SpaceTwins.gba"].ratio', systems))
        self.assertTrue(conf_mod.is_editable('ps3["God of War III (USA) (v02.00)"].core', systems))
        self.assertFalse(conf_mod.is_editable('gba["x.gba"].retroachievements.password', systems))
        self.assertFalse(conf_mod.is_editable('unknown["x"].ratio', systems))
        cf = conf_mod.ConfFile('gba["SpaceTwins.gba"].ratio=3/2\n')
        self.assertEqual(cf.get('gba["SpaceTwins.gba"].ratio'), "3/2")
        cf.set('gba["SpaceTwins.gba"].ratio', "16/9")
        self.assertEqual(cf.get('gba["SpaceTwins.gba"].ratio'), "16/9")
        cf2 = conf_mod.ConfFile('ps3["God of War III (USA) (v02.00)"].core=rpcs3\n')
        self.assertEqual(cf2.get('ps3["God of War III (USA) (v02.00)"].core'), "rpcs3")
        cf2.set('ps3["God of War III (USA) (v02.00)"].ratio', "16/9")
        self.assertEqual(cf2.get('ps3["God of War III (USA) (v02.00)"].ratio'), "16/9")

    def test_valid_songs_path(self):
        import extras

        self.assertTrue(extras.valid_songs_path("/userdata/roms/ports/CloneHero/Songs"))
        self.assertTrue(extras.valid_songs_path("/userdata/system/.clonehero/Songs"))
        self.assertTrue(extras.valid_songs_path("/mnt/nas/clonehero/songs"))
        self.assertTrue(extras.valid_songs_path("/media/usb1/songs"))
        self.assertFalse(extras.valid_songs_path("relative/path"))
        self.assertFalse(extras.valid_songs_path("/etc/passwd"))
        self.assertFalse(extras.valid_songs_path("/userdata/../etc/passwd"))
        self.assertFalse(extras.valid_songs_path('/userdata/x"y'))

    def test_store_extras_ledger(self):
        import tempfile as _tf

        from store import Store

        with _tf.TemporaryDirectory() as td:
            s = Store(Path(td) / "ledger.sqlite")
            rid = s.add_extra(
                kind="recipe",
                name="clonehero",
                version="v1",
                sha256="abc",
                paths=["/userdata/roms/ports/CloneHero"],
                status="installed",
            )
            got = s.latest_extra("clonehero")
            self.assertEqual(got["id"], rid)
            self.assertEqual(got["paths"], ["/userdata/roms/ports/CloneHero"])
            s.set_extra_status(rid, "removed")
            self.assertEqual(s.latest_extra("clonehero")["status"], "removed")


class TestFeatures(unittest.TestCase):
    XML = """<?xml version="1.0"?>
  <features>
    <sharedFeatures>
      <feature name="VIDEO MODE" value="videomode" preset="videomodes" description="d"/>
      <feature name="REWIND" value="rewind">
        <choice name="On" value="1"/><choice name="Off" value="0"/>
      </feature>
    </sharedFeatures>
    <globalFeatures>
      <sharedFeature value="videomode"/>
      <sharedFeature value="rewind"/>
    </globalFeatures>
    <emulator name="rpcs3" features="">
      <sharedFeature value="videomode"/>
      <feature name="PPU DECODER" submenu="CPU" value="rpcs3_ppudecoder">
        <choice name="LLVM" value="Recompiler (LLVM)"/>
      </feature>
    </emulator>
  </features>"""

    SYS = """<?xml version="1.0"?>
  <systemList>
    <system><name>ps3</name>
      <emulators><emulator name="rpcs3"><cores><core default="true">rpcs3</core></cores></emulator></emulators>
    </system>
    <system><name>snes</name>
      <emulators><emulator name="libretro"/></emulators>
    </system>
  </systemList>"""

    def test_parse_and_resolve(self):
        import features

        schema = features.parse_features(self.XML)
        self.assertEqual(len(schema["global"]), 2)
        self.assertEqual(schema["global"][1]["choices"][0]["value"], "1")
        self.assertIn("rpcs3", schema["emu_blocks"])

        mapping = features.parse_systems_cfg(self.SYS)
        self.assertEqual(mapping["ps3"], ["rpcs3"])

        ps3 = features.for_system(schema, "ps3", mapping["ps3"])
        keys = [f["key"] for f in ps3]
        self.assertIn("rpcs3_ppudecoder", keys)
        self.assertIn("videomode", keys)

        # unknown system falls back to global options (per-system override)
        snes = features.for_system(schema, "snes", ["libretro"])
        self.assertEqual([f["key"] for f in snes], ["videomode", "rewind"])


class TestPaths(unittest.TestCase):
    def setUp(self):
        import importlib
        import os
        import tempfile

        import paths

        self.tmp = tempfile.mkdtemp()
        os.environ["BATOCERA_CONTROL_DATA"] = self.tmp
        importlib.reload(paths)
        self.paths = paths

    def test_defaults_resolve_templates(self):
        ef = self.paths.effective()
        self.assertEqual(ef["roms"], "/userdata/roms")
        self.assertEqual(ef["batocera_conf"], "/userdata/system/batocera.conf")
        self.assertEqual(ef["rpcs3"], "/userdata/system/configs/rpcs3")
        self.assertEqual(ef["rpcs3_dev_hdd0_fallback"], "/userdata/saves/ps3/rpcs3/dev_hdd0")

    def test_override_cascades(self):
        self.paths.save({"userdata": "/mnt/ud"})
        ef = self.paths.effective()
        self.assertEqual(ef["userdata"], "/mnt/ud")
        self.assertEqual(ef["roms"], "/mnt/ud/roms")  # follows template
        self.assertEqual(ef["rpcs3"], "/mnt/ud/system/configs/rpcs3")
        self.assertTrue(self.paths.is_custom()["userdata"])

    def test_reset(self):
        self.paths.save({"roms": "/x/roms"})
        self.assertEqual(self.paths.effective()["roms"], "/x/roms")
        self.paths.reset()
        self.assertEqual(self.paths.effective()["roms"], "/userdata/roms")


class TestPresets(unittest.TestCase):
    def setUp(self):
        import importlib
        import os
        import tempfile

        os.environ["BATOCERA_CONTROL_DATA"] = tempfile.mkdtemp()
        import paths

        importlib.reload(paths)
        import presets

        importlib.reload(presets)
        self.paths, self.presets = paths, presets

    def test_defaults_and_modes(self):
        cfg = self.presets.config("lichii")
        self.assertTrue(cfg["dir"].endswith("/lichii"))
        self.assertEqual(cfg["launcher_mode"], "ports")
        self.assertTrue(self.presets.launcher_path("lichii", cfg).endswith("/ports/lichii.sh"))
        # custom launcher file name is preserved
        self.assertTrue(self.presets.launcher_path("lichii", cfg, "Lichii.sh").endswith("/ports/Lichii.sh"))

    def test_hidden_and_custom(self):
        cfg = self.presets.save("lichii", {"launcher_mode": "none"})
        self.assertEqual(self.presets.launcher_path("lichii", cfg), "")
        cfg = self.presets.save(
            "lichii", {"launcher_mode": "custom", "launcher_path": "/userdata/system/x/l.sh"}
        )
        self.assertEqual(self.presets.launcher_path("lichii", cfg), "/userdata/system/x/l.sh")
        cfg = self.presets.save("lichii", {"launcher_mode": "bogus"})
        self.assertEqual(cfg["launcher_mode"], "ports")  # invalid falls back

    def test_dir_is_configurable(self):
        cfg = self.presets.save("heroic", {"dir": "/mnt/games/heroic", "args": "--x", "env": "A=1"})
        self.assertEqual(cfg["dir"], "/mnt/games/heroic")
        self.assertEqual(cfg["args"], "--x")
        self.assertEqual(cfg["env"], "A=1")


class TestLogging(unittest.TestCase):
    def test_redact_secrets(self):
        import logging_setup as ls

        self.assertNotIn("hunter2", ls.redact("wifi.key=hunter2"))
        self.assertNotIn("abc123", ls.redact('{"token": "abc123"}'))
        self.assertNotIn("s3cr3t", ls.redact("--password s3cr3t"))
        self.assertIn("***", ls.redact("global.retroachievements.password=abc"))

    def test_json_formatter_has_fields(self):
        import logging

        import logging_setup as ls

        rec = logging.LogRecord("batocera.access", logging.INFO, __file__, 1, "request", None, None)
        rec.fields = {"status": 200, "path": "/api/health"}
        ls.request_id_var.set("abc123")
        out = ls.JsonFormatter().format(rec)
        import json as _json

        data = _json.loads(out)
        self.assertEqual(data["msg"], "request")
        self.assertEqual(data["status"], 200)
        self.assertEqual(data["req"], "abc123")
        ls.request_id_var.set("-")

    def test_text_formatter_request_id(self):
        import logging

        import logging_setup as ls

        rec = logging.LogRecord("batocera.access", logging.INFO, __file__, 1, "request", None, None)
        rec.fields = {"ms": 1.5}
        ls.request_id_var.set("deadbeefcafe")
        out = ls.TextFormatter().format(rec)
        self.assertIn("req=deadbeef", out)
        self.assertIn("ms=1.5", out)
        ls.request_id_var.set("-")


if __name__ == "__main__":
    unittest.main()
