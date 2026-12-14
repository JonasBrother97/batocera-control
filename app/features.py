"""Batocera settings schema, parsed from the box's own es_features.cfg.

That file is what EmulationStation renders as SYSTEM SETTINGS / ADVANCED
GAME OPTIONS, and it ships with every Batocera version, so the UI is driven
by the installed version instead of a hardcoded list.

Shape of the file:
  <features>
    <sharedFeatures>
      <feature name="POWER MODE" group="POWER OPTIONS" value="powermode" preset=... >
        <choice name="High Performance" value="highperformance"/>
      </feature>
    </sharedFeatures>
    <globalFeatures>
      <sharedFeature value="powermode"/>
    </globalFeatures>
    <emulator name="rpcs3">          (or <cores><core name=...>)
      <sharedFeature value="videomode"/>
      <feature name="PPU DECODER" submenu="CPU" value="rpcs3_ppudecoder">...</feature>
      <systems><system name="x"><feature .../></system></systems>
    </emulator>
  </features>
"""

from __future__ import annotations

import xml.etree.ElementTree as ET


def _feature(el: ET.Element, shared: dict[str, dict]) -> dict | None:
    value = el.get("value")
    if not value:
        return None
    base = shared.get(value, {}) if el.tag == "sharedFeature" else {}
    choices = []
    for ch in el.findall("choice"):
        if ch.get("value") is None:
            continue
        choices.append({"label": ch.get("name") or ch.get("value"), "value": ch.get("value")})
    if not choices:
        for ch in base.get("choices", []):  # sharedFeature: choices live in the definition
            choices.append(ch)
    return {
        "key": value,
        "label": el.get("name") or base.get("name") or value,
        "group": el.get("group") or base.get("group") or "",
        "submenu": el.get("submenu") or base.get("submenu") or "",
        "description": el.get("description") or base.get("description") or "",
        "choices": choices,
        "preset": el.get("preset") or base.get("preset") or "",
        "preset_params": el.get("preset-parameters") or base.get("preset_params") or "",
        "requires": el.get("requires") or base.get("requires") or "",
    }


def _collect(el: ET.Element, shared: dict[str, dict]) -> list[dict]:
    out, seen = [], set()
    for child in list(el):
        if child.tag in ("sharedFeature", "feature"):
            f = _feature(child, shared)
            if f and f["key"] not in seen:
                seen.add(f["key"])
                out.append(f)
    return out


def parse_features(xml_text: str, base_shared: dict[str, dict] | None = None) -> dict:
    root = ET.fromstring(xml_text)  # nosec B314 - es_features.cfg from the box
    shared: dict[str, dict] = dict(base_shared or {})
    shared_el = root.find("sharedFeatures")
    if shared_el is not None:
        for el in shared_el.findall("feature"):
            key = el.get("value")
            if not key:
                continue
            shared[key] = {
                "name": el.get("name") or key,
                "group": el.get("group") or "",
                "submenu": el.get("submenu") or "",
                "description": el.get("description") or "",
                "preset": el.get("preset") or "",
                "preset_params": el.get("preset-parameters") or "",
                "requires": el.get("requires") or "",
                "choices": [
                    {"label": ch.get("name") or ch.get("value"), "value": ch.get("value")}
                    for ch in el.findall("choice")
                    if ch.get("value") is not None
                ],
            }

    global_features = []
    g = root.find("globalFeatures")
    if g is not None:
        global_features = [f for f in _collect(g, shared) if f]

    systems: dict[str, list[dict]] = {}
    emu_blocks: dict[str, dict] = {}
    emulator_names: list[str] = []
    for block in list(root.iter("emulator")) + list(root.iter("core")):
        name = block.get("name")
        if name:
            emulator_names.append(name)
        own = _collect(block, shared)
        per_sys: dict[str, list[dict]] = {}
        for sys_el in block.iter("system"):
            sys_name = sys_el.get("name")
            if not sys_name:
                continue
            feats = _collect(sys_el, shared)
            per_sys.setdefault(sys_name, []).extend(feats)
            bucket = systems.setdefault(sys_name, [])
            have = {f["key"] for f in bucket}
            for f in own + feats:
                if f["key"] not in have:
                    bucket.append(f)
                    have.add(f["key"])
        if name:
            emu_blocks[name] = {"own": own, "systems": per_sys}

    return {
        "shared": shared,
        "global": global_features,
        "systems": systems,
        "emu_blocks": emu_blocks,
        "emulators": [n for n in emulator_names if n],
    }


def merge_schema(base: dict, extra: dict) -> dict:
    """Merge a system-specific es_features_<system>.cfg into the base schema."""
    import copy

    out = copy.deepcopy(base)

    def add_unique(target: list[dict], feats: list[dict]) -> None:
        seen = {f.get("key") for f in target}
        for feat in feats:
            if feat.get("key") not in seen:
                target.append(copy.deepcopy(feat))
                seen.add(feat.get("key"))

    for system_name, feats in (extra.get("systems") or {}).items():
        add_unique(out.setdefault("systems", {}).setdefault(system_name, []), feats)
    for name, block in (extra.get("emu_blocks") or {}).items():
        target = out.setdefault("emu_blocks", {}).setdefault(name, {"own": [], "systems": {}})
        add_unique(target.setdefault("own", []), block.get("own", []))
        for system_name, feats in (block.get("systems") or {}).items():
            add_unique(target.setdefault("systems", {}).setdefault(system_name, []), feats)
    emulators = out.setdefault("emulators", [])
    for name in extra.get("emulators") or []:
        if name not in emulators:
            emulators.append(name)
    return out


def parse_systems_cfg(xml_text: str) -> dict[str, list[str]]:
    """es_systems.cfg -> {system: [emulator names]} (version-driven)."""
    root = ET.fromstring(xml_text)  # nosec B314 - es_features.cfg from the box
    out: dict[str, list[str]] = {}
    for sys_el in root.iter("system"):
        name = (sys_el.findtext("name") or "").strip()
        if not name:
            continue
        emus = [e.get("name") for e in sys_el.iter("emulator") if e.get("name")]
        if emus:
            out[name] = emus
    return out


def for_system(schema: dict, system: str, emulators: list[str]) -> list[dict]:
    """Features EmulationStation would show under ADVANCED SYSTEM OPTIONS."""
    emu_blocks = schema.get("emu_blocks", {})
    out: list[dict] = []
    seen: set[str] = set()

    def add(feats: list[dict]) -> None:
        for f in feats:
            if f["key"] in seen:
                continue
            seen.add(f["key"])
            out.append(f)

    for emu in emulators:
        block = emu_blocks.get(emu)
        if not block:
            continue
        add(block.get("own", []))
        add(block.get("systems", {}).get(system, []))
    add(schema["systems"].get(system, []))
    if not out:  # unknown system: allow overriding the global options per system
        add(schema["global"])
    return out


def fallback_schema(conf_keys: list[str]) -> list[dict]:
    """When es_features.cfg is unavailable: classify existing conf keys."""
    out = []
    for key in conf_keys:
        name = key.split(".")[-1]
        preset = (
            "switchauto"
            if name
            in {
                "rewind",
                "autosave",
                "integerscale",
                "smooth",
                "hud",
                "retroachievements",
                "netplay",
                "bezel_stretch",
            }
            else ""
        )
        out.append(
            {
                "key": key,
                "label": name.replace("_", " ").title(),
                "group": "",
                "submenu": "",
                "description": "",
                "choices": [],
                "preset": preset,
                "preset_params": "",
                "requires": "",
            }
        )
    return out
