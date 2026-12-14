"""batocera.conf parsing/editing with secret redaction.

The file lives at /userdata/system/batocera.conf on the box and contains
credentials in plaintext (RetroAchievements password/token, wifi keys).
This module:
- never returns secret values to the UI (redacted placeholder instead),
- edits only explicitly requested keys, preserving every other line,
- is pure stdlib so it is unit-testable without SSH.
"""

from __future__ import annotations

import re

CONF_PATH = "/userdata/system/batocera.conf"
REDACTED = "\u2022\u2022\u2022\u2022\u2022\u2022"

_SECRET_MARKERS = ("password", "passwd", "token", "secret", ".key", "api_key", "apikey")


def is_secret_key(key: str) -> bool:
    k = key.lower()
    return any(m in k for m in _SECRET_MARKERS)


_LINE_RE = re.compile(r"^(\s*)(#\s*)?([^=]+?)=(.*)$")


class ConfFile:
    def __init__(self, text: str):
        self.lines: list[str] = text.splitlines()

    def get(self, key: str) -> str | None:
        """Value of an active (uncommented) key, without surrounding quotes."""
        for line in self.lines:
            m = _LINE_RE.match(line)
            if m and not m.group(2) and m.group(3).strip() == key:
                return m.group(4).strip().strip('"')
        return None

    def get_any(self, key: str) -> str | None:
        """Value including commented-out defaults (last active wins)."""
        value = self.get(key)
        return value

    def set(self, key: str, value: str | None) -> None:
        """Set (or comment out, when value is None) a key in-place."""
        for i, line in enumerate(self.lines):
            m = _LINE_RE.match(line)
            if m and m.group(3).strip() == key:
                if value is None:
                    self.lines[i] = "#" + line.lstrip("#").strip() if not line.startswith("#") else line
                else:
                    self.lines[i] = f"{key}={value}"
                return
        if value is not None:
            self.lines.append(f"{key}={value}")

    def to_text(self) -> str:
        text = "\n".join(self.lines)
        if not text.endswith("\n"):
            text += "\n"
        return text

    def public_view(self) -> dict[str, dict[str, str | bool]]:
        """Key -> {value, secret} for every key; secrets are redacted."""
        out: dict[str, dict[str, str | bool]] = {}
        for line in self.lines:
            m = _LINE_RE.match(line)
            if not m or m.group(2):
                continue
            key = m.group(3).strip()
            raw = m.group(4).strip().strip('"')
            secret = is_secret_key(key)
            out[key] = {"value": REDACTED if secret else raw, "secret": secret}
        return out

    def diff(self, other: "ConfFile") -> list[dict[str, str]]:
        changes = []
        keys = set(self.public_view()) | set(other.public_view())
        for key in sorted(keys):
            if is_secret_key(key):
                continue
            a = self.get(key)
            b = other.get(key)
            if a != b:
                changes.append({"key": key, "from": a or "", "to": b or ""})
        return changes


# Keys the UI is allowed to change. Anything else is rejected server-side.
GLOBAL_EDITABLE = re.compile(
    r"^(global|display|audio|system|controllers|kodi|splash|updates|wifi|"
    r"es|led)\.[a-z0-9_.\-]+$"
)


def is_editable(key: str, systems: set[str]) -> bool:
    if is_secret_key(key):
        return False
    if GLOBAL_EDITABLE.match(key):
        return True
    prefix, _, suffix = key.partition(".")
    if prefix in systems:
        # Per-system overrides: <system>.<option> (core/emulator/ratio/...)
        return bool(re.fullmatch(r"[a-z0-9_.\-]+", suffix)) and not suffix.startswith("retroachievements")
    # Per-game keys: <system>["<rom>"].<option>
    m = re.fullmatch(r'([a-z0-9\-]+)\["([^"]+)"\]\.([a-z0-9_.\-]+)', key)
    if m and m.group(1) in systems:
        return not m.group(3).strip().startswith("retroachievements")
    return False


def validate_value(key: str, value: str) -> str:
    if "\n" in value or "\r" in value:
        raise ValueError(f"invalid value for {key}: line break not allowed")
    if len(value) > 512:
        raise ValueError(f"value too long for {key}")
    return value
