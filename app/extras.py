"""Extras recipes + parsers (pure stdlib, unit-testable).

Recipes install ONLY under /userdata so they survive batocera-upgrade
(the squashfs base is replaced; userdata is never touched).
"""

from __future__ import annotations

import re


def clonehero_recipe() -> dict:
    """Clone Hero locations, resolved from the configurable paths/presets."""
    import paths
    import presets

    cfg = presets.config("clonehero")
    install_dir = cfg["dir"]
    launcher = presets.launcher_path("clonehero", cfg, "CloneHero.sh")
    return {
        "name": "clonehero",
        "title": "Clone Hero",
        "version": "v1.1.0.6169-final",
        "repo": "clonehero-game/releases",
        "asset": "Linux.x86_64-Standalone.tar",
        "url": (
            "https://github.com/clonehero-game/releases/releases/download/"
            "v1.1.0.6169-final/Linux.x86_64-Standalone.tar"
        ),
        "sha1": "701467079702147b4ba8a5abba85fadd1e8c4b4f",
        "install_dir": install_dir,
        "binary": install_dir + "/Standalone/clonehero",
        "launcher": launcher,
        "songs_dir": paths.get("system") + "/.clonehero/Songs",
        "data_dir": paths.get("system") + "/.clonehero",
    }


_PKG_RE = re.compile(r"^[a-z0-9@._+\-]+$")


def valid_package_name(name: str) -> bool:
    return bool(_PKG_RE.fullmatch(name or ""))


def slugify_app_name(name: str) -> str:
    slug = re.sub(r"[^a-z0-9._-]+", "-", (name or "").lower()).strip("-._")
    return slug[:40].strip("-._")


def valid_appimage_filename(filename: str) -> bool:
    base = (filename or "").rsplit("/", 1)[-1]
    return bool(re.fullmatch(r"[A-Za-z0-9._+\-]+\.AppImage", base, re.IGNORECASE))


def appimage_paths(slug: str, filename: str) -> tuple[str, str]:
    base = filename.rsplit("/", 1)[-1]
    return (f"/userdata/system/{slug}/appimages/{base}", f"/userdata/roms/ports/{slug}.sh")


# Curated AppImage presets (manager-owned recipes; official upstream releases only).
PRESET_APPIMAGES = [
    {
        "slug": "lichii",
        "title": "Lichii",
        "launcher": "Lichii.sh",
        "version": "build-650",
        "repo": "zortos293/Lichii",
        "asset": "lichii-linux-x86_64-pgo.AppImage",
        "url": (
            "https://github.com/zortos293/Lichii/releases/download/build-650/lichii-linux-x86_64-pgo.AppImage"
        ),
        "sha256": "ede87268687c9d6cf54fceb53c996a0babc312456bf934edcbfbbfca1a1628a9",
        "size": 160954872,
        "description": {
            "en": "Nintendo Switch emulator (nx2 branch, Eden/Yuzu lineage). "
            "PGO build recommended upstream. Runs from Ports; needs your own prod.keys in roms/switch.",
            "pt": "Emulador de Nintendo Switch (branch nx2, linhagem Eden/Yuzu). "
            "Build PGO recomendada pelo upstream. Roda pelo Ports; precisa das suas prod.keys em roms/switch.",
        },
    },
    {
        "slug": "heroic",
        "title": "Heroic Games Launcher",
        "launcher": "Heroic.sh",
        "version": "v2.22.4",
        "repo": "Heroic-Games-Launcher/HeroicGamesLauncher",
        "asset": "Heroic-2.22.4-linux-x86_64.AppImage",
        "url": (
            "https://github.com/Heroic-Games-Launcher/HeroicGamesLauncher/releases/download/"
            "v2.22.4/Heroic-2.22.4-linux-x86_64.AppImage"
        ),
        "sha256": "1664fc3c8e746325f049273272a0eae5a7f653bd3eb4534c2e2a26ef90086e99",
        "size": 151000000,
        "description": {
            "en": "Epic, GOG and Amazon games with Wine/Proton. First launch needs account login (keyboard/mouse).",
            "pt": "Jogos de Epic, GOG e Amazon com Wine/Proton. Primeira abertura pede login da conta (teclado/mouse).",
        },
    },
]


_SONGS_LINK = "/userdata/system/.clonehero/Songs"
_SONGS_ALLOWED_PREFIXES = ("/userdata/", "/mnt/", "/media/")


def valid_songs_path(path: str) -> bool:
    """User-defined songs folder: absolute path on user storage areas only."""
    p = (path or "").strip()
    if not p.startswith("/") or len(p) > 512 or '"' in p or "\n" in p or "\r" in p:
        return False
    if ".." in p.split("/"):
        return False
    return p.startswith(_SONGS_ALLOWED_PREFIXES)


SONGS_PRESETS = {
    "local": "/userdata/system/.clonehero/Songs",
    "talos": "/userdata/roms/ports/CloneHero/Songs",
}


def parse_github_latest(data: dict, asset_name: str | None = None) -> dict:
    """Parse a GitHub release JSON -> {tag, asset:{name,url,sha256,size}|None}."""
    assets = data.get("assets") or []
    asset = None
    for a in assets:
        if asset_name and a.get("name") == asset_name:
            asset = a
            break
    if asset is None and not asset_name and assets:
        asset = assets[0]
    if asset is None:
        return {"tag": data.get("tag_name"), "asset": None}
    digest = asset.get("digest") or ""
    sha = digest.split(":", 1)[1] if digest.startswith("sha256:") else ""
    return {
        "tag": data.get("tag_name"),
        "asset": {
            "name": asset.get("name"),
            "url": asset.get("browser_download_url"),
            "sha256": sha,
            "size": asset.get("size") or 0,
        },
    }


_github_cache: dict[str, tuple[float, dict]] = {}


def fetch_github_latest(repo: str, asset_name: str | None = None, max_age: int = 600) -> dict:
    """Latest GitHub release for repo (cached 10 min; cache avoids API rate limits)."""
    import json
    import time
    import urllib.request

    key = f"{repo}::{asset_name or ''}"
    now = time.time()
    hit = _github_cache.get(key)
    if hit and now - hit[0] < max_age:
        return hit[1]
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/releases/latest",
        headers={"User-Agent": "batocera-control", "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(req, timeout=30) as r:  # nosec B310 - fixed https api.github.com URL
        data = json.load(r)
    parsed = parse_github_latest(data, asset_name)
    _github_cache[key] = (now, parsed)
    return parsed


def pretty_rom_name(folder: str) -> str:
    """Display name from a rom folder: drop .iso, language lists and version tags."""
    s = re.sub(r"\.iso$", "", (folder or "").strip(), flags=re.IGNORECASE)
    s = re.sub(r"\s*\((?:[A-Z][a-z](?:,[A-Z][a-z])*)\)", "", s)
    s = re.sub(r"\s*\((?:[A-Z][a-z]){2,}\)", "", s)
    s = re.sub(r"\s*\(v[\d.]+\)", "", s, flags=re.IGNORECASE)
    return " ".join(s.split())


def core_game_name(name: str) -> str:
    s = re.sub(r"\.iso$", "", (name or "").strip(), flags=re.IGNORECASE)
    s = re.sub(r"\([^)]*\)", " ", s)
    s = s.lower().replace("'", "").replace("’", "")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())


def parse_games_yml(text: str) -> dict[str, str]:
    """RPCS3 games.yml: `SERIAL: /path/to/game.iso` -> {core_name: serial}.

    Cores that map to more than one serial (same game, other region) are
    dropped as ambiguous rather than guessed.
    """
    by_core: dict[str, str] = {}
    ambiguous: set[str] = set()
    for line in (text or "").splitlines():
        m = re.match(r'\s*([A-Z]{4}\d{5}):\s*"?(.+?)"?\s*$', line)
        if not m:
            continue
        serial, path = m.group(1), m.group(2)
        rel = path.split("/roms/ps3/", 1)[-1] if "/roms/ps3/" in path else path
        folder = rel.split("/")[0]
        core = core_game_name(folder)
        if not core:
            continue
        if core in by_core and by_core[core] != serial:
            ambiguous.add(core)
        else:
            by_core[core] = serial
    for core in ambiguous:
        by_core.pop(core, None)
    return by_core


def parse_pacman_q(text: str) -> list[dict]:
    out = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and valid_package_name(parts[0]):
            out.append({"name": parts[0], "version": parts[1]})
    return out


def parse_store_xml(text: str) -> list[dict]:
    """Real `batocera-store list` output is XML (verified on the box)."""
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(text or "")  # nosec B314 - batocera-store output from the box
    except Exception:
        return []

    def child_text(el, tag: str) -> str:
        child = el.find(tag)
        return (child.text or "").strip() if child is not None and child.text else ""

    def child_int(el, tag: str) -> int:
        try:
            return int(child_text(el, tag) or 0)
        except ValueError:
            return 0

    packages = []
    for pkg in root.iter("package"):
        name = child_text(pkg, "name")
        if not name:
            continue
        packages.append(
            {
                "name": name,
                "version": child_text(pkg, "available_version"),
                "installed_version": child_text(pkg, "installed_version"),
                "description": child_text(pkg, "description"),
                "download_size": child_int(pkg, "download_size"),
                "installed_size": child_int(pkg, "installed_size"),
                "status": child_text(pkg, "status") or "none",
                "group": child_text(pkg, "group"),
                "repository": child_text(pkg, "repository"),
            }
        )
    return packages


def parse_repositories_xml(text: str) -> list[dict]:
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(text or "")  # nosec B314 - batocera-store output from the box
    except Exception:
        return []
    return [
        {"name": el.get("name") or "", "server": el.get("server") or ""} for el in root.iter("repository")
    ]


def parse_store_list(text: str) -> list[str]:
    """Defensive parse of `batocera-store list` (format may vary)."""
    names: list[str] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith(("/", "#")):
            continue
        token = line.split()[0].strip("[]()")
        if valid_package_name(token) and token not in names:
            names.append(token)
    return names
