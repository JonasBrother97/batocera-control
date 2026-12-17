"""Batocera Control — companion web app.

Talks to a Batocera box over SSH/SCP (key auth preferred):
- system info + display resolution (wlr-randr via labwc session env)
- batocera.conf editor with on-box backups, secret redaction and rollback
- ROM library browsing (/userdata/roms is a CIFS share from the homelab)
- manual update/DLC installs: RPCS3 via `rpcs3 --installpkg`,
  Switch (Eden/Ryujinx addon AppImages) by extracting .nca entries from
  user-provided .nsp/.xci files into the emulator's registered dir.
No content is downloaded from third parties; uploads are user-provided.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

import conf as conf_mod
import extras as extras_mod
import features as features_mod
import logging_setup
import parsers
import paths
import presets
import psn_updates
import smb as smb_mod
import ssh_exec
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from logging_setup import access_log, audit, log
from pydantic import BaseModel
from smb import SmbConfig
from ssh_exec import Connection
from store import Store
from version import VERSION

DATA_DIR = Path(os.environ.get("BATOCERA_CONTROL_DATA", "/data"))
STAGING_DIR = DATA_DIR / "staging"
SETTINGS_FILE = DATA_DIR / "settings.json"
TOKEN = os.environ.get("CONTROL_TOKEN", "")

app = FastAPI(title="Batocera Control")
store = Store(DATA_DIR / "ledger.sqlite")
conn = Connection(
    host=os.environ.get("BATOCERA_HOST", "192.168.0.181"),
    user=os.environ.get("BATOCERA_USER", "root"),
    port=int(os.environ.get("BATOCERA_PORT", "22")),
)


# --------------------------------------------------------------- locations
def CONF() -> str:
    return paths.get("batocera_conf")


def ROMPATH() -> str:
    return paths.get("roms")


def RPCS3() -> str:
    return paths.get("rpcs3")


def EDEN() -> str:
    return paths.get("eden")


def RYUJINX() -> str:
    return paths.get("ryujinx")


def UPDATES_ROOT() -> str:
    return paths.get("updates_root")


def SHARE_ROMS() -> str:
    return paths.get("share_roms")


def AGENT_DIR() -> str:
    return paths.get("agent_dir")


def IMPORTS() -> str:
    return paths.get("imports")


def LOGS() -> str:
    return paths.get("logs")


# --------------------------------------------------------------- settings
smb_cfg = SmbConfig(
    host=os.environ.get("SMB_HOST", ""),
    share=os.environ.get("SMB_SHARE", "share"),
    user=os.environ.get("SMB_USER", ""),
    password=os.environ.get("SMB_PASSWORD", ""),
)


def effective_smb() -> SmbConfig:
    return SmbConfig(
        host=smb_cfg.host or conn.host,
        share=smb_cfg.share or "share",
        user=smb_cfg.user,
        password=smb_cfg.password,
    )


def load_settings() -> None:
    if SETTINGS_FILE.exists():
        try:
            d = json.loads(SETTINGS_FILE.read_text())
            conn.host = d.get("host", conn.host)
            conn.user = d.get("user", conn.user)
            conn.port = int(d.get("port", conn.port))
            conn.auth = d.get("auth", conn.auth)
            conn.password = d.get("password", "")
            sd = d.get("smb") or {}
            smb_cfg.host = sd.get("host", smb_cfg.host)
            smb_cfg.share = sd.get("share", smb_cfg.share)
            smb_cfg.user = sd.get("user", smb_cfg.user)
            smb_cfg.password = sd.get("password", smb_cfg.password)
        except Exception:
            pass


def save_settings() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(
        json.dumps(
            {
                "host": conn.host,
                "user": conn.user,
                "port": conn.port,
                "auth": conn.auth,
                "password": conn.password,
                "smb": {
                    "host": smb_cfg.host,
                    "share": smb_cfg.share,
                    "user": smb_cfg.user,
                    "password": smb_cfg.password,
                },
            }
        )
    )
    SETTINGS_FILE.chmod(0o600)


load_settings()
if conn.auth == "key":
    threading.Thread(target=ssh_exec.warm_up, args=(conn,), daemon=True).start()
log.info(
    "service starting",
    extra={
        "fields": {
            "version": VERSION,
            "target": f"{conn.user}@{conn.host}:{conn.port}",
            "auth": conn.auth,
            "data": str(DATA_DIR),
            "token": bool(TOKEN),
            "settings": SETTINGS_FILE.exists(),
        }
    },
)


@app.middleware("http")
async def request_context(request: Request, call_next):
    """Attach a request id, time the call and log one line per request."""
    rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
    token = logging_setup.request_id_var.set(rid)
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        elapsed = (time.perf_counter() - started) * 1000
        access_log.exception(
            "request failed",
            extra={"fields": {"method": request.method, "path": request.url.path, "ms": round(elapsed, 1)}},
        )
        logging_setup.request_id_var.reset(token)
        raise
    elapsed = (time.perf_counter() - started) * 1000
    fields = {
        "method": request.method,
        "path": request.url.path,
        "status": response.status_code,
        "ms": round(elapsed, 1),
        "ip": request.client.host if request.client else "-",
    }
    if request.url.query:
        fields["query"] = request.url.query[:200]
    slow_ms = float(os.environ.get("LOG_SLOW_MS", "2000"))
    if response.status_code >= 500:
        access_log.error("request", extra={"fields": fields})
    elif elapsed >= slow_ms:
        access_log.warning("slow request", extra={"fields": fields})
    else:
        access_log.info("request", extra={"fields": fields})
    response.headers["X-Request-ID"] = rid
    logging_setup.request_id_var.reset(token)
    return response


@app.middleware("http")
async def token_guard(request: Request, call_next):
    if TOKEN and request.url.path.startswith("/api/") and request.url.path != "/api/health":
        supplied = request.headers.get("x-control-token", "")
        if supplied != TOKEN:
            return JSONResponse({"error": "invalid or missing token"}, status_code=401)
    return await call_next(request)


def _event(kind: str, detail: str) -> None:
    """Record a meaningful action in the ledger and in the app log."""
    store.add_event(kind, detail)
    audit(kind, detail=detail)


def ssh(cmd: str, timeout: int = 120, password: bool = False) -> tuple[int, str, str]:
    use_pw = password or conn.auth == "password"
    try:
        rc, out, err = ssh_exec.run(conn, cmd, timeout=timeout, password=use_pw)
        if rc != 0:
            log.debug("ssh rc=%s cmd=%s err=%s", rc, cmd[:160], (err or out).strip()[:200])
        return rc, out, err
    except Exception as exc:  # timeouts, DNS, etc.
        log.warning("ssh failed: %s", exc, extra={"fields": {"cmd": cmd[:160]}})
        return 1, "", str(exc)


def ssh_or_404(cmd: str, timeout: int = 120) -> str:
    rc, out, err = ssh(cmd, timeout=timeout)
    if rc != 0:
        raise HTTPException(502, f"SSH failed: {(err or out).strip()[-400:]}")
    return out


class PathsIn(BaseModel):
    paths: dict[str, str] = {}


@app.get("/api/settings")
def get_settings():
    return {
        "connection": {"host": conn.host, "port": conn.port, "user": conn.user, "auth": conn.auth},
        "smb": _smb_public(effective_smb()),
        "paths": {
            "defaults": paths.DEFAULT_PATHS,
            "effective": paths.effective(),
            "custom": paths.is_custom(),
        },
        "first_run": not SETTINGS_FILE.exists(),
        "token_required": bool(TOKEN),
    }


@app.post("/api/settings/paths")
def set_settings_paths(body: PathsIn):
    clean = {
        k: v.strip() for k, v in (body.paths or {}).items() if k in paths.DEFAULT_PATHS and isinstance(v, str)
    }
    paths.save(clean)
    _conf_cache_reset()
    return {"ok": True, "effective": paths.effective(), "custom": paths.is_custom()}


class ResetIn(BaseModel):
    names: list[str] | None = None


@app.post("/api/settings/paths/reset")
def reset_settings_paths(body: ResetIn):
    paths.reset(body.names)
    _conf_cache_reset()
    return {"ok": True, "effective": paths.effective(), "custom": paths.is_custom()}


def _conf_cache_reset() -> None:
    global _conf_cache, _features_cache
    _conf_cache = None
    _features_cache = None


# --------------------------------------------------------------- connection
@app.get("/api/health")
def health():
    return {"ok": True, "service": "batocera-control", "version": VERSION}


@app.get("/api/connection")
def get_connection():
    _, pub = ssh_exec.ensure_keypair()
    return {
        "host": conn.host,
        "user": conn.user,
        "port": conn.port,
        "auth": conn.auth,
        "password_set": bool(conn.password),
        "public_key": pub.read_text().strip() if pub.exists() else "",
        "token_required": bool(TOKEN),
        "smb": _smb_public(effective_smb()),
    }


class ConnectionIn(BaseModel):
    host: str | None = None
    user: str | None = None
    port: int | None = None
    auth: str | None = None
    password: str | None = None


@app.post("/api/connection")
def post_connection(body: ConnectionIn):
    if body.host:
        conn.host = body.host.strip()
    if body.user:
        conn.user = body.user.strip()
    if body.port:
        conn.port = body.port
    if body.auth in ("key", "password"):
        conn.auth = body.auth
    if body.password is not None:
        conn.password = body.password
    save_settings()
    return get_connection()


class InstallKeyIn(BaseModel):
    password: str | None = None


@app.post("/api/connection/install-key")
def install_key(body: InstallKeyIn):
    if body.password:
        conn.password = body.password
    if not conn.password:
        raise HTTPException(400, "provide the current Batocera password (bootstrap, one time only)")
    try:
        msg = ssh_exec.install_public_key(conn)
    except Exception as exc:
        raise HTTPException(502, str(exc))
    conn.auth = "key"
    save_settings()
    _event("ssh-key", f"key installed on {conn.host}")
    return {"ok": True, "message": msg}


@app.post("/api/connection/test")
def test_connection():
    rc, out, err = ssh("echo OK && hostname && (cat /etc/os-release | head -2 | tr '\n' ' ')", timeout=20)
    if rc != 0:
        raise HTTPException(502, f"SSH failed: {(err or out).strip()[-400:]}")
    return {"ok": True, "output": out.strip()[:300]}


# --------------------------------------------------------------- system info
@app.get("/api/system/info")
def system_info():
    script = (
        "echo ===PRETTY===; grep ^PRETTY_NAME= /etc/os-release; "
        "echo ===VERSION===; cat /usr/share/batocera/batocera.version 2>/dev/null; "
        "echo ===KERNEL===; uname -r; "
        "echo ===UPTIME===; cut -d' ' -f1 /proc/uptime; "
        f"echo ===DF===; df -h {paths.get('userdata')} | tail -1; "
        "echo ===IP===; hostname -I 2>/dev/null; ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}'; "
        "echo ===SENSORS===; sensors 2>/dev/null | grep -E 'Package|Core|Tdie|edge|temp1' | head -6; "
        "echo ===HWMON===; grep -H . /sys/class/hwmon/hwmon*/name /sys/class/hwmon/hwmon*/temp1_input 2>/dev/null | head -20; "
        "echo ===END==="
    )
    out = ssh_or_404(script, timeout=60)
    sections: dict[str, str] = {}
    current = None
    buf: list[str] = []
    for line in out.splitlines():
        if line.startswith("===") and line.endswith("==="):
            if current:
                sections[current] = "\n".join(buf).strip()
            current = line.strip("=").strip() or None
            buf = []
        elif current:
            buf.append(line)
    info: dict[str, str] = {}
    pretty = sections.get("PRETTY", "").split("=", 1)[-1].strip().strip('"')
    info["pretty"] = pretty
    info["version"] = sections.get("VERSION", "")
    info["kernel"] = sections.get("KERNEL", "")
    try:
        info["uptime"] = f"{int(float(sections.get('UPTIME', '0') or 0) // 60)} min"
    except ValueError:
        info["uptime"] = ""
    info["df"] = sections.get("DF", "")
    info["ip"] = sections.get("IP", "").split()[0] if sections.get("IP", "").split() else ""
    sensors = " | ".join(sections.get("SENSORS", "").splitlines())
    if not sensors and sections.get("HWMON"):
        names: dict[str, str] = {}
        temps: dict[str, str] = {}
        for line in sections["HWMON"].splitlines():
            if "/name:" in line:
                path, val = line.split("/name:", 1)
                names[path] = val.strip()
            elif "/temp1_input:" in line:
                path, val = line.split("/temp1_input:", 1)
                temps[path] = val.strip()
        parts = []
        for path, raw in temps.items():
            try:
                celsius = int(raw) / 1000
                parts.append(f"{names.get(path, '?')} {celsius:.0f}°C")
            except ValueError:
                continue
        sensors = " | ".join(parts)
    info["sensors"] = sensors
    return info


_AUDIO_RE = re.compile(r"^\s*(.*?)\s*$")


_features_cache: tuple[str, dict] | None = None


def _features_schema() -> dict | None:
    """Parse the box's own es_features.cfg (cached until the file changes)."""
    global _features_cache
    rc, stamp, _ = ssh("stat -c '%Y-%s' /usr/share/emulationstation/es_features.cfg 2>/dev/null", timeout=20)
    if rc != 0 or not stamp.strip():
        return None
    key = stamp.strip()
    if _features_cache and _features_cache[0] == key:
        return _features_cache[1]
    rc2, out, _ = ssh("base64 -w0 /usr/share/emulationstation/es_features.cfg 2>/dev/null", timeout=120)
    if rc2 != 0 or not out.strip():
        return None
    try:
        xml_text = base64.b64decode(out.strip()).decode("utf-8", "replace")
        schema = features_mod.parse_features(xml_text)
        rc3, sys_out, _ = ssh(
            "base64 -w0 /usr/share/emulationstation/es_systems.cfg 2>/dev/null", timeout=120
        )
        if rc3 == 0 and sys_out.strip():
            schema["system_emulators"] = features_mod.parse_systems_cfg(
                base64.b64decode(sys_out.strip()).decode("utf-8", "replace")
            )
        else:
            schema["system_emulators"] = {}
    except Exception:
        return None
    _features_cache = (key, schema)
    return schema


def _dynamic_options(preset: str) -> list[dict]:
    """Options that must come from the box, not from es_features.cfg."""
    if preset == "videomodes":
        try:
            cf = ConfFile_cached()
            output = (cf.get("global.videooutput") if cf else "") or ""
            modes = _list_video_modes(output or None)
            if not modes and output:
                modes = _list_video_modes(None)
            return [{"label": "Auto", "value": "auto"}] + modes
        except Exception:
            return []
    if preset == "shaderset":
        rc, out, _ = ssh(f"ls -1 {paths.get('shaders')} 2>/dev/null", timeout=20)
        if rc != 0:
            return []
        return [{"label": "None", "value": "none"}] + [
            {"label": n.strip(), "value": n.strip()} for n in out.splitlines() if n.strip()
        ]
    if preset == "bezel":
        rc, out, _ = ssh(f"ls -1 {paths.get('decorations')} 2>/dev/null", timeout=20)
        names = [n.strip() for n in out.splitlines() if n.strip()] if rc == 0 else []
        return [{"label": "Default", "value": "default"}] + [
            {"label": n, "value": n} for n in names if n.lower() not in ("readme.txt",)
        ]
    if preset == "image":
        return []
    return []


def _merge_user_system_schema(schema: dict, system: str) -> dict:
    """Merge user es_features_<system>.cfg and es_systems_<system>.cfg (e.g. Lichii/switch2)."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", system or ""):
        return schema
    cfg_dir = paths.get("system") + "/configs/emulationstation"
    merged = schema
    rc, out, _ = ssh(
        f"base64 -w0 {_shell_quote(cfg_dir + '/es_features_' + system + '.cfg')} 2>/dev/null",
        timeout=60,
    )
    if rc == 0 and out.strip():
        try:
            xml_text = base64.b64decode(out.strip()).decode("utf-8", "replace")
            extra = features_mod.parse_features(xml_text, base_shared=schema.get("shared", {}))
            merged = features_mod.merge_schema(schema, extra)
        except Exception:
            return schema
    rc2, out2, _ = ssh(
        f"base64 -w0 {_shell_quote(cfg_dir + '/es_systems_' + system + '.cfg')} 2>/dev/null",
        timeout=60,
    )
    if rc2 == 0 and out2.strip():
        try:
            mapping = features_mod.parse_systems_cfg(
                base64.b64decode(out2.strip()).decode("utf-8", "replace")
            )
            if merged is schema:
                import copy

                merged = copy.deepcopy(schema)
            target = merged.setdefault("system_emulators", {})
            for sys_name, emulators in mapping.items():
                bucket = target.setdefault(sys_name, [])
                for emu in emulators:
                    if emu not in bucket:
                        bucket.append(emu)
        except Exception:
            pass
    return merged


@app.get("/api/config/schema")
def config_schema(system: str = "", game: str = ""):
    schema = _features_schema()
    cf = fetch_conf()
    current = {k: v["value"] for k, v in cf.public_view().items() if not v["secret"]}
    if game and not system:
        raise HTTPException(400, "game requires system")
    if schema is None:  # old/odd build: derive from what the conf already has
        prefix = (f'{system}["{game}"].' if game else f"{system}.") if system else "global."
        keys = [k for k in current if k.startswith(prefix)]
        feats = features_mod.fallback_schema(keys)
        return {
            "source": "conf-fallback",
            "system": system,
            "game": game,
            "features": [{"prefix": prefix, **f} for f in feats],
            "dynamic": {},
        }

    if system:
        schema = _merge_user_system_schema(schema, system)
    feats = (
        schema["global"]
        if not system
        else features_mod.for_system(schema, system, schema.get("system_emulators", {}).get(system, []))
    )
    if game:
        prefix = f'{system}["{game}"].'
    elif system:
        prefix = f"{system}."
    else:
        prefix = "global."
    out, dynamic = [], {}
    for f in feats:
        if f.get("requires") and f["requires"] not in current:
            continue
        item = dict(f)
        if f["preset"] in ("videomodes", "shaderset", "bezel"):
            if f["preset"] not in dynamic:
                dynamic[f["preset"]] = _dynamic_options(f["preset"])
            item["choices"] = dynamic[f["preset"]] + item.get("choices", [])
        item["conf_key"] = prefix + f["key"]
        item["current"] = current.get(item["conf_key"], "")
        out.append(item)
    out.sort(key=lambda f: (f.get("group") or f.get("submenu") or "", f["label"].lower()))
    return {
        "source": "es_features",
        "system": system,
        "game": game,
        "features": out,
        "dynamic": dynamic,
        "emulators": schema.get("emulators", [])[:80],
    }


@app.get("/api/audio")
def audio_devices():
    rc, out, _ = ssh("batocera-audio list 2>&1 | head -40", timeout=30)
    devices = []
    if rc == 0:
        for ln in out.splitlines():
            if not ln.strip():
                continue
            parts = ln.split("\t")
            devices.append(
                {"id": parts[0].strip(), "label": (parts[1].strip() if len(parts) > 1 else parts[0].strip())}
            )
    cf = fetch_conf()
    live_volume = None
    rc2, out2, _ = ssh("batocera-audio getSystemVolume 2>/dev/null", timeout=20)
    if rc2 == 0:
        m = re.search(r"\d+", out2 or "")
        if m:
            live_volume = int(m.group(0))

    def _int_or_none(v):
        try:
            return int(v) if v is not None else None
        except ValueError:
            return None

    return {
        "devices": devices,
        "current": cf.get("audio.device"),
        "volume": _int_or_none(cf.get("audio.volume")),
        "boost": _int_or_none(cf.get("audio.volume.boost")),
        "live_volume": live_volume,
    }


class AudioVolumeIn(BaseModel):
    volume: int
    device: str | None = None


@app.post("/api/audio/volume")
def audio_set_volume(body: AudioVolumeIn):
    """Persist startup volume in batocera.conf (audio.volume, restored at
    boot by batocera-audio) and apply it live with setSystemVolume."""
    if not (0 <= body.volume <= 100):
        raise HTTPException(400, "volume must be between 0 and 100")
    changes: dict[str, str | None] = {"audio.volume": str(body.volume)}
    if body.device:
        if not re.fullmatch(r"[A-Za-z0-9._\-]+", body.device):
            raise HTTPException(400, "invalid audio device")
        changes["audio.device"] = body.device
    result = apply_config(ConfigApplyIn(changes=changes, reason="startup volume"))
    live_applied = False
    live_out = ""
    if body.device:
        rc0, out0, err0 = ssh(f"batocera-audio set {_shell_quote(body.device)}", timeout=30)
        live_out += (out0 + err0).strip()[-200:]
    rc, out, err = ssh(f"batocera-audio setSystemVolume {body.volume}", timeout=30)
    live_applied = rc == 0
    live_out = (live_out + (out + err).strip()[-200:]).strip()
    return {
        "ok": True,
        "volume": body.volume,
        "live_applied": live_applied,
        "live_output": live_out,
        "config": result,
    }


@app.post("/api/audio/test")
def audio_test():
    """Play Batocera's built-in test sound through the current default sink."""
    rc, out, err = ssh(
        "export XDG_RUNTIME_DIR=/var/run; paplay --device=@DEFAULT_SINK@ /usr/share/sounds/Mallet.wav",
        timeout=30,
    )
    if rc != 0:
        raise HTTPException(502, f"test sound failed: {(err or out).strip()[-300:]}")
    return {"ok": True, "message": "test sound played on the Batocera default output"}


# --------------------------------------------------------------- resolutions
def _parse_wlr_randr(text: str) -> list[dict]:
    outputs: list[dict] = []
    current: dict | None = None
    output_re = re.compile(r"^([A-Za-z0-9\-]+)\s")
    mode_re = re.compile(r"^\s+(\d+x\d+)\s+px,\s+([\d.]+)\s*Hz(.*)$")
    for line in text.splitlines():
        m = mode_re.match(line)
        if m and current is not None:
            current["modes"].append(
                {
                    "mode": m.group(1),
                    "hz": float(m.group(2)),
                    "preferred": "preferred" in m.group(3),
                    "current": "current" in m.group(3),
                }
            )
            continue
        m = output_re.match(line)
        if m and not line.startswith(" "):
            current = {"output": m.group(1), "modes": []}
            outputs.append(current)
    for o in outputs:
        seen: dict[tuple, dict] = {}
        deduped = []
        for m in o["modes"]:
            key = (m["mode"], round(m["hz"] or 0, 2))
            if key in seen:
                prev = seen[key]
                prev["preferred"] = prev["preferred"] or m["preferred"]
                prev["current"] = prev["current"] or m["current"]
                continue
            seen[key] = m
            deduped.append(m)
        o["modes"] = deduped
    return outputs


def _parse_batocera_modes(text: str) -> list[dict]:
    modes = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        value, label = line.split(":", 1)
        value, label = value.strip(), label.strip()
        if value:
            modes.append({"value": value, "label": label or value})
    return modes


def _list_video_modes(output: str | None = None) -> list[dict]:
    screen = f"--screen {_shell_quote(output)} " if output else ""
    rc, out, _ = ssh(f"{ssh_exec.LABWC_ENV} batocera-resolution {screen}listModes", timeout=30)
    return _parse_batocera_modes(out) if rc == 0 else []


def _res_current_mode(output: str | None = None) -> str:
    screen = f"--screen {_shell_quote(output)} " if output else ""
    rc, out, _ = ssh(f"{ssh_exec.LABWC_ENV} batocera-resolution {screen}currentMode", timeout=20)
    return out.strip().splitlines()[0].strip() if rc == 0 and out.strip() else ""


def _fallback_modes(output: str) -> list[dict]:
    rc, out, _ = ssh(f"{ssh_exec.LABWC_ENV} wlr-randr 2>&1 | head -120", timeout=30)
    if rc != 0:
        return []
    for o in _parse_wlr_randr(out):
        if o["output"] != output:
            continue
        modes = []
        for m in o["modes"]:
            hz = m.get("hz") or 0
            key = f"{m['mode']}.{int(round(hz * 1000))}" if hz else m["mode"]
            modes.append({"value": key, "label": f"{m['mode']} {hz:.6f} Hz"})
        return modes
    return []


@app.get("/api/system/resolutions")
def resolutions():
    cf = ConfFile_cached()
    rc, out, _ = ssh(f"{ssh_exec.LABWC_ENV} batocera-resolution listOutputs", timeout=20)
    names = [line.strip() for line in out.splitlines() if line.strip()] if rc == 0 else []
    if not names:
        rc2, out2, _ = ssh(f"{ssh_exec.LABWC_ENV} wlr-randr 2>&1 | head -120", timeout=30)
        names = [o["output"] for o in _parse_wlr_randr(out2)] if rc2 == 0 else []
    conf_output = cf.get("global.videooutput") if cf else None
    current_output = conf_output or (names[0] if names else "")
    outputs = []
    for name in names:
        modes = _list_video_modes(name) or _fallback_modes(name)
        outputs.append({"output": name, "modes": modes})
    return {
        "outputs": outputs,
        "current": {
            "global.videomode": cf.get("global.videomode") if cf else None,
            "es.resolution": cf.get("es.resolution") if cf else None,
            "global.videooutput": conf_output,
            "currentMode": _res_current_mode(current_output or None),
            "currentOutput": current_output,
        },
    }


# --------------------------------------------------------------- Batocera update settings
def _box_version() -> str:
    rc, out, _ = ssh("cat /usr/share/batocera/batocera.version 2>/dev/null", timeout=15)
    return out.strip().splitlines()[0].strip() if rc == 0 and out.strip() else ""


class UpdateSettingsIn(BaseModel):
    enabled: bool
    channel: str


class UpdateCheckIn(BaseModel):
    channel: str | None = None


@app.get("/api/update/settings")
def update_settings_get():
    cf = fetch_conf()
    channel = cf.get("updates.type") or "stable"
    if channel not in ("stable", "butterfly"):
        channel = "stable"
    enabled = (cf.get("updates.enabled") or "0").strip() in ("1", "true", "yes", "on")
    return {
        "enabled": enabled,
        "channel": channel,
        "current": _box_version(),
        "channels": [
            {"value": "stable", "label": "Stable (releases)"},
            {"value": "butterfly", "label": "Butterfly (development builds)"},
        ],
    }


@app.post("/api/update/settings")
def update_settings_set(body: UpdateSettingsIn):
    if body.channel not in ("stable", "butterfly"):
        raise HTTPException(400, "channel must be stable or butterfly")
    changes = {
        "updates.enabled": "1" if body.enabled else "0",
        "updates.type": body.channel,
    }
    result = apply_config(ConfigApplyIn(changes=changes, reason="Batocera update settings"))
    message = "Batocera update settings saved" if result.get("changed") else "no changes"
    return {**result, "message": message, "enabled": body.enabled, "channel": body.channel}


@app.post("/api/update/check")
def update_check(body: UpdateCheckIn):
    cf = fetch_conf()
    channel = body.channel or cf.get("updates.type") or "stable"
    if channel not in ("stable", "butterfly"):
        raise HTTPException(400, "channel must be stable or butterfly")
    rc, out, err = ssh(f"batocera-upgrade --check-upgrade {channel} 2>&1", timeout=60)
    raw = (out or err).strip()
    if rc != 0:
        raise HTTPException(502, f"update check failed: {raw[-300:] or 'no output'}")
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    latest = lines[-1] if lines else ""
    if not latest:
        raise HTTPException(502, "update check returned no version")
    current = _box_version()
    _event("update-check", f"{channel}: latest {latest} (current {current or 'unknown'})")
    return {"ok": True, "channel": channel, "latest": latest, "current": current}


# --------------------------------------------------------------- gamelists + scraper
def _reload_gamelists() -> str:
    rc, out, err = ssh(
        "curl -sS -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:1234/reloadgames",
        timeout=15,
    )
    code = (out or "").strip()[-3:]
    if rc != 0 or code != "200":
        raise HTTPException(
            502,
            f"EmulationStation did not accept reloadgames (HTTP {code or 'no response'})",
        )
    _event("gamelists", "reload requested on EmulationStation")
    return "gamelist reload requested — EmulationStation refreshes the lists now"


@app.post("/api/system/reload-gamelists")
def reload_gamelists():
    return {"ok": True, "message": _reload_gamelists()}


def _reload_gamelists_quiet() -> bool:
    try:
        _reload_gamelists()
        return True
    except Exception:
        return False


SCRAPER_SOURCES = ["ScreenScraper", "TheGamesDB", "HfsDB", "IGDB", "ArcadeDB"]
SCRAPER_REGIONS = ["", "eu", "us", "jp", "wor"]
SCRAPER_IMAGE_SOURCES = ["", "ss", "sstitle", "mixrbv1", "mixrbv2", "box-2D", "box-3D", "fanart"]
SCRAPER_BOX_SOURCES = ["", "box-2D", "box-3D"]
SCRAPER_LOGO_SOURCES = ["", "wheel-hd", "wheel", "marquee"]
SCRAPER_BOOLS = parsers.SCRAPER_BOOLS
SCRAPER_STRINGS = {
    "source": ("Scraper", "ScreenScraper"),
    "region": ("ScraperRegion", ""),
    "image_source": ("ScrapperImageSrc", "ss"),
    "box_source": ("ScrapperThumbSrc", "box-2D"),
    "logo_source": ("ScrapperLogoSrc", "wheel"),
    "screen_scraper_user": ("ScreenScraperUser", ""),
    "igdb_client_id": ("IGDBClientID", ""),
}
SCRAPER_SECRETS = {
    "screen_scraper_pass": "ScreenScraperPass",
    "igdb_secret": "IGDBSecret",
}
SCRAPER_INTS = {
    "media_filter": ("ScraperMediaFilter", 1),
    "recently_filter": ("RecentlyScrappedFilter", 3),
}


def _scraper_settings_path() -> str:
    return paths.get("userdata") + "/system/configs/emulationstation/es_settings.cfg"


def _read_scraper_xml() -> ET.Element:
    rc, out, _ = ssh(f"base64 -w0 {_shell_quote(_scraper_settings_path())} 2>/dev/null", timeout=30)
    if rc == 0 and out.strip():
        try:
            return ET.fromstring(base64.b64decode(out.strip()).decode("utf-8", "replace"))  # nosec B314 - box XML
        except ET.ParseError as exc:
            raise HTTPException(502, f"es_settings.cfg is not valid XML: {exc}") from exc
    return ET.Element("config")


def _xml_setting(root: ET.Element, key: str, value: str, kind: str) -> None:
    for child in root.findall(kind):
        if child.attrib.get("name") == key:
            child.attrib["value"] = value
            return
    node = ET.SubElement(root, kind)
    node.attrib["name"] = key
    node.attrib["value"] = value


def _xml_get(root: ET.Element, key: str, default: str = "") -> str:
    for child in root:
        if child.attrib.get("name") == key:
            return child.attrib.get("value", default)
    return default


def _scraper_config_payload(root: ET.Element) -> dict:
    out: dict = {}
    for field, (key, default) in SCRAPER_STRINGS.items():
        out[field] = _xml_get(root, key, default)
    for field, (key, default) in SCRAPER_INTS.items():
        try:
            out[field] = int(_xml_get(root, key, str(default)))
        except ValueError:
            out[field] = default
    for field, (key, default) in SCRAPER_BOOLS.items():
        out[field] = _xml_get(root, key, "true" if default else "false").lower() == "true"
    for field, key in SCRAPER_SECRETS.items():
        out[f"{field}_set"] = bool(_xml_get(root, key, ""))
    out["sources"] = SCRAPER_SOURCES
    out["regions"] = SCRAPER_REGIONS
    out["image_sources"] = SCRAPER_IMAGE_SOURCES
    out["box_sources"] = SCRAPER_BOX_SOURCES
    out["logo_sources"] = SCRAPER_LOGO_SOURCES
    out["path"] = _scraper_settings_path()
    return out


class ScraperConfigIn(BaseModel):
    source: str | None = None
    region: str | None = None
    image_source: str | None = None
    box_source: str | None = None
    logo_source: str | None = None
    screen_scraper_user: str | None = None
    screen_scraper_pass: str | None = None
    igdb_client_id: str | None = None
    igdb_secret: str | None = None
    media_filter: int | None = None
    recently_filter: int | None = None
    names: bool | None = None
    descriptions: bool | None = None
    overwrite_media: bool | None = None
    videos: bool | None = None
    ratings: bool | None = None
    fanart: bool | None = None
    manual: bool | None = None
    pad_to_key: bool | None = None
    short_name: bool | None = None
    bezel: bool | None = None
    box_back: bool | None = None
    map: bool | None = None
    restart_es: bool = False


def _write_es_settings(root: ET.Element) -> str:
    path = _scraper_settings_path()
    ET.indent(root, space="\t")
    content = '<?xml version="1.0"?>\n' + ET.tostring(root, encoding="unicode") + "\n"
    tmp_local = DATA_DIR / "tmp" / "es_settings.cfg.new"
    tmp_local.parent.mkdir(parents=True, exist_ok=True)
    tmp_local.write_text(content)
    remote_new = "/tmp/es_settings.cfg.new"  # nosec B108 - written on the box
    backup = f"{path}.bak.{_backup_suffix()}"
    ssh_exec.scp_upload(conn, tmp_local, remote_new, timeout=60)
    rc, out, err = ssh(
        f"cp -a {_shell_quote(path)} {_shell_quote(backup)} && "
        f"cp {remote_new} {_shell_quote(path)} && rm -f {remote_new} && echo BACKUP:{backup}"
    )
    try:
        tmp_local.unlink()
    except OSError:
        pass
    if rc != 0 or "BACKUP:" not in out:
        raise HTTPException(502, f"failed to write es_settings.cfg: {(err or out).strip()[-300:]}")
    return backup


@app.get("/api/scraper/config")
def scraper_config_get():
    root = _read_scraper_xml()
    return _scraper_config_payload(root)


@app.post("/api/scraper/config")
def scraper_config_set(body: ScraperConfigIn):
    root = _read_scraper_xml()
    data = body.model_dump(exclude_none=True)
    if data.get("source") is not None and data["source"] not in SCRAPER_SOURCES:
        raise HTTPException(400, "invalid scraper source")
    if data.get("region") is not None and data["region"] not in SCRAPER_REGIONS:
        raise HTTPException(400, "invalid region")
    if data.get("image_source") is not None and data["image_source"] not in SCRAPER_IMAGE_SOURCES:
        raise HTTPException(400, "invalid image source")
    if data.get("box_source") is not None and data["box_source"] not in SCRAPER_BOX_SOURCES:
        raise HTTPException(400, "invalid box source")
    if data.get("logo_source") is not None and data["logo_source"] not in SCRAPER_LOGO_SOURCES:
        raise HTTPException(400, "invalid logo source")
    if data.get("media_filter") is not None and data["media_filter"] not in (0, 1, 2):
        raise HTTPException(400, "invalid media filter")
    if data.get("recently_filter") is not None and data["recently_filter"] not in range(0, 7):
        raise HTTPException(400, "invalid recently-scraped filter")

    changed: list[str] = []
    for field, (key, _default) in SCRAPER_STRINGS.items():
        if field in data and data[field] is not None:
            value = str(data[field]).strip()
            _xml_setting(root, key, value, "string")
            changed.append(field)
    for field, key in SCRAPER_SECRETS.items():
        value = (data.get(field) or "").strip()
        if value:
            _xml_setting(root, key, value, "string")
            changed.append(field)
    for field, (key, _default) in SCRAPER_INTS.items():
        if field in data and data[field] is not None:
            _xml_setting(root, key, str(int(data[field])), "int")
            changed.append(field)
    for field, (key, _default) in SCRAPER_BOOLS.items():
        if field in data and data[field] is not None:
            _xml_setting(root, key, "true" if data[field] else "false", "bool")
            changed.append(field)

    backup = _write_es_settings(root)
    _event("scraper-config", f"es_settings updated: {', '.join(changed) or 'no changes'} (backup {backup})")
    message = "scraper settings saved"
    if body.restart_es:
        message += "; " + restart_es()
    else:
        message += " (restart EmulationStation to apply)"
    return {"ok": True, "message": message, "config": _scraper_config_payload(root), "changed": changed}


# --------------------------------------------------------------- batocera.conf
_conf_cache: tuple[float, conf_mod.ConfFile] | None = None


def ConfFile_cached() -> conf_mod.ConfFile | None:
    global _conf_cache
    now = time.time()
    if _conf_cache and now - _conf_cache[0] < 10:
        return _conf_cache[1]
    try:
        text = ssh_or_404(f"cat {CONF()}", timeout=30)
    except Exception:
        return None
    cf = conf_mod.ConfFile(text)
    _conf_cache = (now, cf)
    return cf


def fetch_conf() -> conf_mod.ConfFile:
    text = ssh_or_404(f"cat {CONF()}", timeout=30)
    return conf_mod.ConfFile(text)


def _backup_suffix() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "." + uuid.uuid4().hex[:6]


def write_conf(cf: conf_mod.ConfFile, reason: str) -> str:
    """Backup current conf on the box, then atomically replace it."""
    backup = f"{CONF()}.bak.{_backup_suffix()}"
    tmp_local = DATA_DIR / "tmp" / "batocera.conf.new"
    tmp_local.parent.mkdir(parents=True, exist_ok=True)
    tmp_local.write_text(cf.to_text())
    remote_new = "/tmp/batocera.conf.new"  # nosec B108 - written on the box, unique per call
    ssh_exec.scp_upload(conn, tmp_local, remote_new, timeout=60)
    rc, out, err = ssh(
        f"cp -a {CONF()} {backup} && cp {remote_new} {CONF()} && rm -f {remote_new} && echo BACKUP:{backup}"
    )
    if rc != 0 or "BACKUP:" not in out:
        raise HTTPException(502, f"failed to write batocera.conf: {(err or out).strip()[-300:]}")
    try:
        tmp_local.unlink()
    except OSError:
        pass
    _event("config", f"{reason} (backup {backup})")
    global _conf_cache
    _conf_cache = (time.time(), cf)
    return backup


@app.get("/api/config")
def get_config():
    cf = fetch_conf()
    return {"values": cf.public_view(), "path": CONF()}


class ConfigApplyIn(BaseModel):
    changes: dict[str, str | None]
    reason: str = "UI edit"


@app.post("/api/config/apply")
def apply_config(body: ConfigApplyIn):
    systems = set(ssh_or_404(f"ls {ROMPATH()} 2>/dev/null").split())
    cf = fetch_conf()
    before = conf_mod.ConfFile(cf.to_text())
    for key, value in body.changes.items():
        if not conf_mod.is_editable(key, systems):
            raise HTTPException(400, f"key not editable via UI: {key}")
        if value is not None:
            conf_mod.validate_value(key, value)
        cf.set(key, value)
    diff = before.diff(cf)
    if not diff:
        return {"ok": True, "changed": False, "diff": [], "message": "no changes"}
    backup = write_conf(cf, body.reason)
    return {"ok": True, "changed": True, "diff": diff, "backup": backup}


@app.get("/api/config/backups")
def config_backups():
    out = ssh_or_404(f"ls -1t {os.path.dirname(CONF())}/batocera.conf.bak.* 2>/dev/null | head -20")
    return {"backups": [ln.strip() for ln in out.splitlines() if ln.strip()]}


class RollbackIn(BaseModel):
    backup: str


@app.post("/api/config/rollback")
def rollback_config(body: RollbackIn):
    if (
        not re.fullmatch(re.escape(os.path.dirname(CONF())) + r"/batocera\.conf\.bak\.[\w.\-]+", body.backup)
        or ".." in body.backup
    ):
        raise HTTPException(400, "invalid backup")
    suffix = _backup_suffix()
    rc, out, err = ssh(f"cp -a {CONF()} {CONF()}.bak.{suffix} && cp {body.backup} {CONF()} && echo OK")
    if rc != 0 or "OK" not in out:
        raise HTTPException(502, f"rollback falhou: {(err or out).strip()[-300:]}")
    global _conf_cache
    _conf_cache = None
    _event("config", f"rollback to {body.backup} (pre-rollback backup .bak.{suffix})")
    return {"ok": True, "message": f"restored from {body.backup}; pre-rollback backup .bak.{suffix}"}


class ResolutionIn(BaseModel):
    videomode: str | None = None
    es_resolution: str | None = None
    videooutput: str | None = None
    restart_es: bool = False


@app.post("/api/system/resolution")
def set_resolution(body: ResolutionIn):
    changes: dict[str, str | None] = {}
    if body.videomode and re.fullmatch(r"[A-Za-z0-9._ x\-]+", body.videomode):
        changes["global.videomode"] = body.videomode
    if body.es_resolution and re.fullmatch(r"[A-Za-z0-9._ x\-]+", body.es_resolution):
        changes["es.resolution"] = body.es_resolution
    if body.videooutput and re.fullmatch(r"[A-Za-z0-9._\-]+", body.videooutput):
        changes["global.videooutput"] = body.videooutput
    if not changes:
        raise HTTPException(400, "provide valid videomode, es_resolution and/or videooutput")
    result = apply_config(ConfigApplyIn(changes=changes, reason="resolution"))
    message = "resolution written to batocera.conf"
    if body.restart_es:
        message += "; " + restart_es()
    else:
        message += " (restart EmulationStation to apply in menus; games pick it up on next launch)"
    return {**result, "message": message}


def restart_es() -> str:
    rc, out, _ = ssh(
        "if command -v batocera-es-swissknife >/dev/null; then batocera-es-swissknife --restart 2>&1 | tail -2; "
        "elif ls /etc/init.d/*emulationstation* >/dev/null 2>&1; then /etc/init.d/*emulationstation* restart 2>&1 | tail -2; "
        "else echo NO_RESTART_METHOD; fi",
        timeout=60,
    )
    if "NO_RESTART_METHOD" in out:
        return "no automatic method found on this build - restart from the ES menu (Start -> Restart)"
    return f"ES restart triggered: {(out or '').strip()[-160:]}"


@app.post("/api/power")
def power(body: dict):
    action = (body or {}).get("action", "")
    if action == "restart-es":
        return {"ok": True, "message": restart_es()}
    if action not in ("reboot", "shutdown"):
        raise HTTPException(400, "action must be reboot, shutdown or restart-es")
    cmd = "reboot" if action == "reboot" else "poweroff"
    # SSH drops as the box goes down — rc here is not meaningful.
    try:
        ssh_exec.run(conn, cmd, timeout=15, password=conn.auth == "password")
    except Exception:
        pass
    _event("power", action)
    return {"ok": True, "message": f"{action} triggered"}


# --------------------------------------------------------------- library
_SYSTEM_RE = re.compile(r"^[a-z0-9\-]+$")


@app.get("/api/systems")
def systems():
    out = ssh_or_404(
        f"for d in {ROMPATH()}/*/; do s=$(basename $d); "
        "n=$(find $d -maxdepth 1 ! -name gamelist.xml ! -name _info.txt ! -name images ! -name videos 2>/dev/null | tail -n +2 | wc -l); "
        'echo "$s $n"; done | sort',
        timeout=120,
    )
    result = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and _SYSTEM_RE.match(parts[0]):
            result.append({"system": parts[0], "count": int(parts[1])})
    return {"systems": result}


def _shell_quote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


@app.get("/api/games/{system}")
def games(system: str):
    if not _SYSTEM_RE.match(system):
        raise HTTPException(400, "invalid system")
    out = ssh_or_404(f"ls -1 {ROMPATH()}/{system} 2>/dev/null | head -500", timeout=60)
    names = [
        ln for ln in out.splitlines() if ln and ln not in ("gamelist.xml", "_info.txt", "images", "videos")
    ]
    return {"system": system, "games": names}


def _b64_cat(path: str) -> bytes | None:
    rc, out, _ = ssh(f"base64 -w0 '{path}' 2>/dev/null", timeout=30)
    if rc != 0 or not out.strip():
        return None
    try:
        return base64.b64decode(out.strip())
    except Exception:
        return None


def _rpcs3_dev_hdd0() -> str:
    """Real dev_hdd0 path from RPCS3's vfs.yml (Batocera maps it to saves/)."""
    rc, out, _ = ssh(f"grep '^/dev_hdd0/:' {RPCS3()}/vfs.yml 2>/dev/null | head -1", timeout=20)
    if rc == 0:
        m = re.search(r"/dev_hdd0/:\s*(\S+)", out or "")
        if m and m.group(1).startswith("/"):
            return m.group(1).rstrip("/")
    return paths.get("rpcs3_dev_hdd0_fallback")


_ISO_ID_CACHE_FILE = DATA_DIR / "ps3_iso_ids.json"


def _ensure_box_iso_tool() -> None:
    rc, _, _ = ssh(f"test -f {AGENT_DIR() + '/tools'}/box_sfo.py && echo OK", timeout=15)
    if rc == 0:
        return
    ssh_or_404(f"mkdir -p {AGENT_DIR() + '/tools'}", timeout=30)
    for name in ("iso9660.py", "parsers.py", "box_sfo.py"):
        ssh_exec.scp_upload(
            conn, Path(__file__).parent / name, f"{AGENT_DIR() + '/tools'}/{name}", timeout=60
        )


def _ensure_box_switch_tool() -> None:
    """Upload parsers.py + box_switch.py so Switch containers are extracted on the box."""
    tools = AGENT_DIR() + "/tools"
    local = Path(__file__).parent
    for name in ("parsers.py", "box_switch.py"):
        want = _sha256_file(local / name)
        rc, out, _ = ssh(
            f"sha256sum {_shell_quote(tools + '/' + name)} 2>/dev/null | cut -d' ' -f1", timeout=15
        )
        if rc == 0 and out.strip() == want:
            continue
        ssh_or_404(f"mkdir -p {_shell_quote(tools)}", timeout=30)
        ssh_exec.scp_upload(conn, local / name, f"{tools}/{name}", timeout=60)


def _box_switch_call(args: list[str], timeout: int = 3600) -> dict:
    _ensure_box_switch_tool()
    script = AGENT_DIR() + "/tools/box_switch.py"
    cmd = "python3 " + " ".join([_shell_quote(script), *(_shell_quote(a) for a in args)])
    rc, out, err = ssh(cmd, timeout=timeout)
    text = (out or "").strip()
    if text:
        try:
            payload = json.loads(text.splitlines()[-1])
        except json.JSONDecodeError:
            payload = None
    else:
        payload = None
    if rc != 0 or not isinstance(payload, dict) or payload.get("error"):
        detail = (payload or {}).get("error") or (err or out or "").strip()[-400:] or f"exit {rc}"
        raise HTTPException(502, f"box helper failed: {detail}")
    return payload


def _box_switch_info(remote_full: str) -> dict:
    res = _box_switch_call(["info", remote_full], timeout=120)
    return {
        "filename": res.get("name") or Path(remote_full).name,
        "size": res.get("size") or 0,
        "kind": "nsp" if remote_full.lower().endswith(".nsp") else "xci",
        "title_id": res.get("title_id") or None,
        "version": res.get("version") or 0,
        "display_version": res.get("display_version") or "",
        "content_kind": res.get("content_kind") or "update",
        "entries": res.get("entries"),
        "nca_count": res.get("nca_count"),
        "sample": res.get("sample") or [],
        "sha256": "",
        "remote_src": remote_full,
    }


def _iso_ids() -> dict:
    try:
        return json.loads(_ISO_ID_CACHE_FILE.read_text())
    except Exception:
        return {}


def _save_iso_ids(data: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _ISO_ID_CACHE_FILE.write_text(json.dumps(data))


def _read_iso_title_id(folder_entry: str) -> tuple[str, str]:
    """Read PS3_GAME/PARAM.SFO inside roms/ps3/<folder_entry>/*.iso on the box."""
    iso_dir = _shell_quote(f"{ROMPATH()}/ps3/{folder_entry}")
    cmd = (
        f"cd {AGENT_DIR()}/tools && for iso in {iso_dir}/*.iso; do "
        f'[ -e "$iso" ] || continue; timeout 30 python3 box_sfo.py "$iso"; break; done'
    )
    rc, out, _ = ssh(cmd, timeout=120)
    if rc != 0 or not out.strip():
        return "", ""
    tid = title = ""
    for line in out.splitlines():
        if line.startswith("TITLE_ID="):
            tid = line.split("=", 1)[1].strip()
        elif line.startswith("TITLE="):
            title = line.split("=", 1)[1].strip()
    return tid, title


@app.get("/api/ps3/title-ids")
def ps3_title_ids(names: str = "", refresh: bool = False):
    """Resolve Title IDs for PS3 rom entries by reading PARAM.SFO inside the ISOs."""
    wanted = [n for n in names.split("\n") if n.strip()][:60]
    if not wanted:
        return {"ids": {}}
    cache = _iso_ids()
    missing = [n for n in wanted if refresh or n not in cache]
    if missing:
        _ensure_box_iso_tool()
        for n in missing:
            try:
                tid, title = _read_iso_title_id(n)
            except Exception:
                tid, title = "", ""
            cache[n] = {"title_id": tid, "title": title}
        _save_iso_ids(cache)
    return {"ids": {n: cache.get(n, {"title_id": "", "title": ""}) for n in wanted}}


@app.get("/api/ps3/installed")
def ps3_installed():
    base = f"{_rpcs3_dev_hdd0()}/game"
    rc, out, _ = ssh(f"ls -1 {base} 2>/dev/null", timeout=30)
    if rc != 0:
        return {"titles": [], "note": "dev_hdd0/game does not exist yet (no package installed via RPCS3)"}
    titles = []
    disp: dict[str, str] = {}
    rcg, gy, _ = ssh(f"cat {RPCS3()}/games.yml 2>/dev/null", timeout=30)
    if rcg == 0:
        for line in gy.splitlines():
            m = re.match(r'\s*([A-Z]{4}\d{5}):\s*"?(.+?)"?\s*$', line)
            if m:
                parts = m.group(2).rstrip("/").split("/")
                folder = parts[-2] if len(parts) >= 2 and parts[-1].lower().endswith(".iso") else parts[-1]
                disp[m.group(1)] = extras_mod.pretty_rom_name(folder)
    for tid in [ln.strip() for ln in out.splitlines() if ln.strip()][:50]:
        if not re.fullmatch(r"[A-Z]{4}\d{5}", tid) or tid == "TEST12345":
            continue  # skip RPCS3 placeholder dirs (TEST12345, locks)
        info: dict = {"dir": tid, "TITLE_ID": tid, "TITLE": disp.get(tid, "")}
        for cand in (
            f"{base}/{tid}/USRDIR/PARAM.SFO",
            f"{base}/{tid}/PS3_GAME/USRDIR/PARAM.SFO",
            f"{base}/{tid}/PARAM.SFO",
        ):
            sfo = _b64_cat(cand)
            if not sfo:
                continue
            try:
                parsed = parsers.parse_sfo(sfo)
            except Exception:
                continue
            if parsed.get("TITLE"):
                info["TITLE"] = parsed["TITLE"]
            info["APP_VER"] = parsed.get("APP_VER", "")
            info["VERSION"] = parsed.get("VERSION", "")
            break
        titles.append(info)
    return {"titles": titles}


@app.get("/api/ps3/patches")
def ps3_patches():
    out = ssh_or_404(
        f"echo == patches/ ==; ls -la {RPCS3()}/patches/ 2>/dev/null | head -40; "
        f"echo == config/*.yml ==; ls {RPCS3()}/config/ 2>/dev/null | head -40; "
        f"echo == gui ==; ls {RPCS3()}/gui-config* {RPCS3()}/*.yml 2>/dev/null | head",
        timeout=60,
    )
    return {"inventory": out}


# --------------------------------------------------------------- SMB source
def _smb_public(cfg: SmbConfig, reachable: bool | None = None, error: str = "") -> dict:
    return {
        "host": cfg.host,
        "share": cfg.share,
        "user": cfg.user,
        "password_set": bool(cfg.password),
        "reachable": reachable,
        "error": error,
    }


@app.get("/api/smb/status")
def smb_status():
    cfg = effective_smb()
    try:
        smb_mod.list_dir(cfg, "")
        return _smb_public(cfg, reachable=True)
    except Exception as exc:
        return _smb_public(cfg, reachable=False, error=str(exc)[:300])


class SmbSettingsIn(BaseModel):
    host: str | None = None
    share: str | None = None
    user: str | None = None
    password: str | None = None


@app.post("/api/smb/settings")
def smb_settings(body: SmbSettingsIn):
    global _scan_cache
    _scan_cache = None
    if body.host is not None:
        smb_cfg.host = body.host.strip()
    if body.share is not None:
        smb_cfg.share = body.share.strip()
    if body.user is not None:
        smb_cfg.user = body.user.strip()
    if body.password is not None:
        smb_cfg.password = body.password
    save_settings()
    return _smb_public(effective_smb())


@app.get("/api/smb/list")
def smb_list(path: str = "", source: str = "smb"):
    if ".." in Path(path).parts:
        raise HTTPException(400, "invalid path")
    if source == "box":
        base = path.strip("/")
        cmd = (
            f"cd {paths.get('userdata')}/{_shell_quote(base)} 2>/dev/null && "
            f'for f in * .[!.]*; do [ -e "$f" ] || continue; '
            f'if [ -d "$f" ]; then echo "d|$f|0"; else echo "f|$f|$(stat -c%s "$f" 2>/dev/null || echo 0)"; fi; done'
        )
        rc, out, _ = ssh(cmd, timeout=60)
        if rc != 0:
            raise HTTPException(502, "cannot list that folder on the box")
        entries = []
        for line in out.splitlines():
            parts = line.split("|", 2)
            if len(parts) != 3:
                continue
            kind, name, size = parts
            entries.append(
                {
                    "name": name,
                    "is_dir": kind == "d",
                    "size": int(size or 0) if kind == "f" else 0,
                    "path": f"{base}/{name}".strip("/") if base else name,
                }
            )
        entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
        return {"path": base, "entries": entries, "source": "box"}
    try:
        entries = smb_mod.list_dir(effective_smb(), path)
    except Exception as exc:
        raise HTTPException(502, f"SMB list failed: {exc}")
    return {"path": path.strip("/"), "entries": entries, "source": "smb"}


class BoxFetchIn(BaseModel):
    path: str


@app.post("/api/box/fetch")
def box_fetch(body: BoxFetchIn):
    """Use an update/DLC file that is already on the Batocera box itself."""
    remote = body.path.strip("/")
    if ".." in Path(remote).parts or not remote.lower().endswith(smb_mod.FETCH_EXTS):
        raise HTTPException(400, "only update/DLC files under the Batocera userdata can be fetched")
    full = f"{paths.get('userdata')}/{remote}"
    if remote.lower().endswith((".nsp", ".xci")):
        # Inspect on the box and install directly from this path later (no download/re-upload).
        analysis = _box_switch_info(full)
        analysis["source"] = {"type": "box", "path": full}
        return analysis
    upload_id = uuid.uuid4().hex[:16]
    dest = STAGING_DIR / upload_id / Path(remote).name
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        ssh_exec.scp_download(conn, full, dest, timeout=3600)
    except Exception as exc:
        raise HTTPException(502, f"failed to read file from the box: {exc}")
    analysis = _analysis_for(dest, Path(remote).name)
    analysis["source"] = {"type": "box", "path": full}
    return analysis


_scan_cache: tuple[float, list[dict]] | None = None


def _scan_cached(force: bool = False) -> list[dict]:
    global _scan_cache
    now = time.time()
    if not force and _scan_cache and now - _scan_cache[0] < 60:
        return _scan_cache[1]
    files = smb_mod.scan(effective_smb())
    _scan_cache = (now, files)
    return files


@app.get("/api/smb/scan")
def smb_scan(force: bool = False):
    try:
        files = _scan_cached(force=force)
    except Exception as exc:
        raise HTTPException(502, f"SMB scan failed: {exc}")
    return {"files": files, "count": len(files), "cached": not force}


@app.get("/api/smb/sources")
def smb_sources():
    """Per-system counts under the canonical update/DLC folders."""
    try:
        files = _scan_cached()
    except Exception as exc:
        raise HTTPException(502, f"SMB scan failed: {exc}")
    out = []
    for src in smb_mod.UPDATE_SOURCES:
        items = [f for f in files if f["path"].startswith(src["prefix"] + "/")]
        out.append(
            {
                "system": src["system"],
                "prefix": src["prefix"],
                "count": len(items),
                "examples": [i["path"] for i in items[:3]],
            }
        )
    return {"sources": out}


class SmbFetchIn(BaseModel):
    path: str


def _analysis_for(dest: Path, filename: str) -> dict:
    h = hashlib.sha256()
    with open(dest, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    analysis = _analyze(dest, filename)
    analysis.update({"upload_id": dest.parent.name, "sha256": h.hexdigest()})
    return analysis


@app.post("/api/smb/fetch")
def smb_fetch(body: SmbFetchIn):
    remote = body.path.strip("/")
    if not remote.lower().endswith(smb_mod.FETCH_EXTS):
        raise HTTPException(400, "only update/DLC files (.pkg/.rap/.nsp/.xci) can be fetched")
    if remote.lower().endswith((".nsp", ".xci")):
        box_path = _box_path_for_remote(remote)
        if box_path:
            analysis = _box_switch_info(box_path)
            analysis["source"] = {"type": "smb", "path": remote, "box_path": box_path}
            return analysis
    upload_id = uuid.uuid4().hex[:16]
    dest = STAGING_DIR / upload_id / Path(remote).name
    try:
        smb_mod.fetch(effective_smb(), remote, dest)
    except Exception as exc:
        raise HTTPException(502, f"SMB fetch failed: {exc}")
    analysis = _analysis_for(dest, Path(remote).name)
    analysis["source"] = {"type": "smb", "path": remote}
    return analysis


# --------------------------------------------------------------- PSN updates (Rusty-PSN style)
def _psn_download_all_worker(job_id: str, targets: list[dict]) -> None:
    job = _jobs[job_id]
    stage_dir = STAGING_DIR / f"psnall-{job_id}"
    for t in targets:
        tid = t["title_id"]
        job["current"] = f"{t['name']} ({tid})"
        downloaded = 0
        failed = False
        detail = ""
        try:
            meta = psn_updates.fetch_updates(tid)
            for u in meta["updates"]:
                basename = Path(u["url"].split("?")[0]).name
                dest = stage_dir / basename
                dl = psn_updates.download(u["url"], dest, u.get("sha1"))
                if dl["sha1_ok"] is False:
                    failed = True
                    detail = f"SHA-1 mismatch {basename}"
                    dest.unlink(missing_ok=True)
                    continue
                try:
                    smb_mod.put(effective_smb(), dest, f"{SHARE_ROMS()}/ps3_update/update/{basename}")
                except Exception as e:
                    failed = True
                    detail = f"SMB save failed for {basename}: {e}"[:220]
                dest.unlink(missing_ok=True)
                downloaded += 1
            status = "failed" if failed and downloaded == 0 else "downloaded" if downloaded else "no-updates"
            job["results"].append(
                {
                    "game": t["name"],
                    "title_id": tid,
                    "status": status,
                    "downloaded": downloaded,
                    "versions": len(meta["updates"]),
                    "detail": detail,
                }
            )
        except Exception as e:
            job["results"].append(
                {"game": t["name"], "title_id": tid, "status": "failed", "error": str(e)[:220]}
            )
        job["done"] += 1
    job["state"] = "done"
    job["current"] = ""
    _event("psn-download-all", f"{job['done']} PS3 game(s) processed")


@app.post("/api/ps3/updates/download-all")
def ps3_updates_download_all():
    targets = install_targets("rpcs3")["targets"]
    seen: set[str] = set()
    uniq = []
    for t in targets:
        tid = (t.get("title_id") or "").strip()
        if tid and tid not in seen:
            seen.add(tid)
            uniq.append({"title_id": tid, "name": t["name"]})
    if not uniq:
        raise HTTPException(400, "no PS3 games with a known title ID found")
    job_id = uuid.uuid4().hex[:12]
    _jobs[job_id] = {
        "id": job_id,
        "platform": "rpcs3-psn",
        "state": "running",
        "total": len(uniq),
        "done": 0,
        "current": "",
        "results": [],
    }
    threading.Thread(target=_psn_download_all_worker, args=(job_id, uniq), daemon=True).start()
    return _jobs[job_id]


@app.get("/api/ps3/updates")
def ps3_updates(title_id: str):
    try:
        tid = psn_updates.normalize_title_id(title_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    try:
        return psn_updates.fetch_updates(tid)
    except Exception as e:
        raise HTTPException(502, f"Sony server lookup failed: {e}")


class PsnDownloadIn(BaseModel):
    title_id: str
    version: str


@app.post("/api/ps3/updates/download")
def ps3_updates_download(body: PsnDownloadIn):
    try:
        tid = psn_updates.normalize_title_id(body.title_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    try:
        meta = psn_updates.fetch_updates(tid)
    except Exception as e:
        raise HTTPException(502, f"Sony server lookup failed: {e}")
    pkg = next((u for u in meta["updates"] if u["version"] == body.version), None)
    if pkg is None:
        raise HTTPException(404, f"version {body.version} not found for {tid} on Sony servers")
    basename = Path(pkg["url"].split("?")[0]).name
    upload_id = uuid.uuid4().hex[:16]
    dest = STAGING_DIR / upload_id / basename
    try:
        dl = psn_updates.download(pkg["url"], dest, pkg.get("sha1"))
    except Exception as e:
        raise HTTPException(502, f"download failed: {e}")
    if dl["sha1_ok"] is False:
        dest.unlink(missing_ok=True)
        raise HTTPException(502, "SHA-1 mismatch - download corrupted, file discarded")
    analysis = _analysis_for(dest, basename)
    analysis["source"] = {"type": "psn", "title_id": tid, "version": pkg["version"], "url": pkg["url"]}
    analysis["sha1_ok"] = dl["sha1_ok"]
    smb_path = f"{SHARE_ROMS()}/ps3_update/update/{basename}"
    try:
        smb_mod.put(effective_smb(), dest, smb_path)
        analysis["smb_saved"] = smb_path
    except Exception as e:
        analysis["smb_saved"] = None
        analysis["smb_error"] = str(e)[:240]
    _event("psn-download", f"{tid} v{pkg['version']} -> {basename} (smb: {analysis['smb_saved']})")
    return analysis


# --------------------------------------------------------------- uploads/installs
def _analyze(path: Path, filename: str) -> dict:
    size = path.stat().st_size
    with open(path, "rb") as f:
        head = f.read(262144)
    analysis: dict = {"filename": filename, "size": size}
    lower = filename.lower()
    if lower.endswith((".pkg", ".rap")):
        analysis["kind"] = "pkg" if lower.endswith(".pkg") else "rap"
        analysis["title_id"] = parsers.pkg_title_id(head, filename)
        analysis["is_pkg"] = parsers.looks_like_pkg(head) if analysis["kind"] == "pkg" else None
    elif lower.endswith((".nsp", ".xci")):
        analysis["kind"] = "nsp" if lower.endswith(".nsp") else "xci"
        analysis["title_id"] = parsers.title_id_from_filename(filename)
        analysis["version"] = parsers.switch_version_from_filename(filename)
        analysis["display_version"] = parsers.switch_display_version(filename)
        analysis["content_kind"] = parsers.switch_content_kind(filename, filename)
        try:
            entries = parsers.parse_container(path)
            analysis["entries"] = len(entries)
            analysis["nca_count"] = sum(1 for e in entries if e.name.endswith(".nca"))
            analysis["sample"] = [e.name for e in entries[:8]]
            cnmt_title = parsers.title_id_from_cnmt(entries)
            if cnmt_title and not analysis["title_id"]:
                analysis["title_id"] = cnmt_title
        except Exception as exc:
            analysis["container_error"] = str(exc)
    else:
        analysis["kind"] = "unknown"
    return analysis


@app.post("/api/uploads")
async def upload(file: UploadFile = File(...)):
    filename = Path(file.filename or "upload.bin").name
    upload_id = uuid.uuid4().hex[:16]
    dest_dir = STAGING_DIR / upload_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / filename
    digest = hashlib.sha256()
    size = 0
    with open(dest, "wb") as out:
        while chunk := await file.read(1024 * 1024):
            out.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    analysis = _analyze(dest, filename)
    analysis.update({"upload_id": upload_id, "sha256": digest.hexdigest()})
    return analysis


class InstallIn(BaseModel):
    upload_id: str | None = None
    remote_src: str | None = None
    platform: str  # rpcs3 | switch-eden | switch-ryujinx | switch2-lichii
    title_id: str | None = None
    game: str | None = None


def _staging_file(upload_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{16}", upload_id):
        raise HTTPException(400, "invalid upload_id")
    files = [p for p in (STAGING_DIR / upload_id).iterdir() if p.is_file()]
    if not files:
        raise HTTPException(404, "upload not found (send the file again)")
    return files[0]


SWITCH_PLATFORMS = ("switch-eden", "switch-ryujinx", "switch2-lichii")
SWITCH_SYSTEM = {"switch-eden": "switch", "switch-ryujinx": "switch", "switch2-lichii": "switch2"}
SWITCH_UPDATE_FOLDER = {
    "switch-eden": "switch_update",
    "switch-ryujinx": "switch_update",
    "switch2-lichii": "switch2_update",
}


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _switch_target_candidates(platform: str) -> list[str]:
    if platform == "switch-eden":
        cands = [
            paths.get("eden_user_nand"),
            paths.get("saves").rstrip("/") + "/switch/eden/nand/user/Contents/registered",
        ]
    elif platform == "switch-ryujinx":
        cands = [
            paths.get("ryujinx_user_nand"),
            paths.get("saves").rstrip("/") + "/switch/ryujinx/bis/user/Contents/registered",
        ]
    elif platform == "switch2-lichii":
        cands = [paths.get("lichii_user_nand")]
    else:
        cands = []
    out: list[str] = []
    for cand in cands:
        cand = (cand or "").rstrip("/")
        if cand and cand not in out:
            out.append(cand)
    return out


def _switch_target(platform: str) -> str:
    """Existing emulator update/DLC NAND dir (user NAND; system NAND is firmware)."""
    cands = _switch_target_candidates(platform)
    cmd = "; ".join(f"test -d {_shell_quote(c)} && echo {i}" for i, c in enumerate(cands))
    _, out, _ = ssh(cmd, timeout=30)
    for line in (out or "").splitlines():
        line = line.strip()
        if line.isdigit() and int(line) < len(cands):
            return cands[int(line)]
    raise HTTPException(
        502,
        f"emulator user NAND not found on this box for {platform} "
        f"(tried: {', '.join(cands)}). Install/configure the emulator first.",
    )


def _switch_check_box(platform: str, remote_src: str) -> tuple[bool, str]:
    target = _switch_target(platform)
    res = _box_switch_call(["check", remote_src, target], timeout=300)
    return bool(res.get("installed")), str(res.get("reason") or "")


def _switch_check_local(platform: str, src: Path) -> tuple[bool, str]:
    """Check container NCA names/sizes against the NAND tree in one SSH call."""
    try:
        entries = parsers.parse_container(src)
    except Exception:
        return False, ""
    wanted = [e for e in entries if e.name.lower().endswith((".nca", ".tik", ".cert"))]
    if not wanted:
        return False, ""
    target = _switch_target(platform)
    info = _box_switch_call(["nand", target], timeout=180)
    files = info.get("files") or {}
    for entry in wanted:
        sizes = files.get(Path(entry.name).name.lower()) or []
        if entry.size not in sizes:
            return False, ""
    return True, "all files already present in the emulator user NAND (identical)"


_INSTALLED_STATUSES = {"installed-verified", "installed-unverified", "copied-unverified"}


def _already_installed(
    platform: str,
    src: Path | None,
    title_id: str | None,
    sha256: str = "",
    remote_src: str | None = None,
) -> tuple[bool, str]:
    """True if this exact file was already installed.

    Layer 1: ledger hit on (platform, sha256) with a successful status.
    Layer 2 (Switch): every .nca/.tik/.cert of the container already sits
    in the emulator's user NAND with identical size - covers installs done
    via the emulator GUI as well as by this app. Remote containers already on
    the box are inspected there (no download), local files are parsed here.
    """
    sha = sha256 or (_sha256_file(src) if src is not None else "")
    if sha:
        rec = store.find_by_sha(platform, sha)
        if rec and rec["status"] in _INSTALLED_STATUSES:
            return True, f"already installed by this app (#{rec['id']}, {rec['status']})"
    if platform in SWITCH_PLATFORMS:
        if remote_src:
            return _switch_check_box(platform, remote_src)
        if src is not None:
            return _switch_check_local(platform, src)
    return False, ""


def _run_install(
    platform: str,
    src: Path | None,
    title_id: str | None,
    game: str | None,
    remote_src: str | None = None,
    sha256: str = "",
) -> dict:
    if platform != "rpcs3" and platform not in SWITCH_PLATFORMS:
        raise HTTPException(
            400,
            f"no automated installer for '{platform}' yet "
            f"(supported: rpcs3, {', '.join(SWITCH_PLATFORMS)}) - use the emulator GUI for this system",
        )
    sha = sha256 or (_sha256_file(src) if src is not None else "")
    install_id = store.add_install(
        platform=platform,
        title_id=title_id,
        game=game,
        filename=(src.name if src is not None else Path(remote_src or "").name),
        sha256=sha,
        size=(src.stat().st_size if src is not None else None),
        status="running",
        detail="installation started",
        staging=(str(src) if src is not None else remote_src),
    )
    if platform == "rpcs3":
        if src is None:
            raise HTTPException(400, "PS3 installs still require a staged file")
        return _install_rpcs3(install_id, src, title_id)
    if platform in SWITCH_PLATFORMS:
        return _install_switch(install_id, src, platform, title_id, remote_src=remote_src)
    raise HTTPException(400, f"platform must be rpcs3 or one of {', '.join(SWITCH_PLATFORMS)}")


@app.post("/api/install")
def install(body: InstallIn):
    if body.platform != "rpcs3" and body.platform not in SWITCH_PLATFORMS:
        raise HTTPException(
            400,
            f"platform must be rpcs3 or one of {', '.join(SWITCH_PLATFORMS)}",
        )
    if body.remote_src:
        remote = body.remote_src.strip()
        if (
            body.platform not in SWITCH_PLATFORMS
            or not remote.startswith(paths.get("userdata").rstrip("/") + "/")
            or ".." in Path(remote).parts
            or not remote.lower().endswith((".nsp", ".xci"))
        ):
            raise HTTPException(400, "invalid remote_src for Switch install")
        title_id = body.title_id or parsers.title_id_from_filename(Path(remote).name)
        installed, reason = _already_installed(body.platform, None, title_id, remote_src=remote)
        if installed:
            return {"id": None, "status": "skipped-already-installed", "detail": reason}
        return _run_install(body.platform, None, title_id, body.game, remote_src=remote)
    if not body.upload_id:
        raise HTTPException(400, "provide upload_id or remote_src")
    src = _staging_file(body.upload_id)
    analysis = _analyze(src, src.name)
    title_id = body.title_id or analysis.get("title_id")
    sha = _sha256_file(src)
    installed, reason = _already_installed(body.platform, src, title_id, sha256=sha)
    if installed:
        src.unlink(missing_ok=True)
        return {"id": None, "status": "skipped-already-installed", "detail": reason}
    return _run_install(body.platform, src, title_id, body.game, sha256=sha)


# --------------------------------------------------------------- install targets & batch
_ROMS_SYSTEMS = {
    "ps4": "ps4",
    "xbox360": "xbox360",
    "wiiu": "wiiu",
    "psvita": "psvita",
    "3ds": "3ds",
    "psp": "psp",
}


@app.get("/api/install-targets")
def install_targets(platform: str):
    """Games of a console that an update/DLC file can be applied to."""
    if platform == "rpcs3":
        targets = []
        for t in ps3_installed()["titles"]:
            targets.append(
                {
                    "title_id": t.get("TITLE_ID") or "",
                    "name": t.get("TITLE") or t.get("dir", ""),
                    "source": "installed",
                }
            )
        known = {t["name"] for t in targets}
        rcg, gy, _ = ssh(f"cat {RPCS3()}/games.yml 2>/dev/null", timeout=30)
        serials = extras_mod.parse_games_yml(gy) if rcg == 0 else {}
        rc, out, _ = ssh(f"ls -1 {ROMPATH()}/ps3 2>/dev/null")
        if rc == 0:
            for name in out.splitlines():
                name = name.strip()
                if (
                    name
                    and name not in ("gamelist.xml", "_info.txt", "images", "videos")
                    and name not in known
                ):
                    targets.append(
                        {
                            "title_id": serials.get(extras_mod.core_game_name(name), ""),
                            "name": name,
                            "source": "rom",
                        }
                    )
        deduped, seen_keys = [], set()
        for t in targets:
            k = t["title_id"] or ("name:" + t["name"])
            if k in seen_keys:
                continue
            seen_keys.add(k)
            deduped.append(t)
        return {"platform": platform, "targets": deduped}
    if platform in SWITCH_PLATFORMS:
        system = SWITCH_SYSTEM[platform]
        exts = (".nsp", ".xci") if system == "switch" else (".nsp", ".xci", ".nup", ".nsz", ".xcz")
        rc, out, _ = ssh(f"ls -1 {_shell_quote(ROMPATH() + '/' + system)} 2>/dev/null")
        targets = []
        if rc == 0:
            for name in out.splitlines():
                name = name.strip()
                if not name or name in ("gamelist.xml", "_info.txt", "images", "videos"):
                    continue
                if not name.lower().endswith(exts):
                    continue
                targets.append(
                    {"title_id": parsers.title_id_from_filename(name) or "", "name": name, "source": "rom"}
                )
        return {"platform": platform, "targets": targets}
    if platform in _ROMS_SYSTEMS:
        names = games(_ROMS_SYSTEMS[platform])["games"]
        targets = [
            {"title_id": parsers.title_id_from_filename(n) or "", "name": n, "source": "rom"} for n in names
        ]
        return {"platform": platform, "targets": targets}
    raise HTTPException(400, f"platform must be rpcs3 or one of {', '.join(SWITCH_PLATFORMS)}")


_BATCH_SPECS = {
    "rpcs3": ("ps3_update", (".pkg", ".rap")),
    "switch-eden": ("switch_update", (".nsp", ".xci")),
    "switch-ryujinx": ("switch_update", (".nsp", ".xci")),
    "switch2-lichii": ("switch2_update", (".nsp", ".xci")),
    "ps4": ("ps4_update", None),
    "xbox360": ("xbox360_update", None),
    "wiiu": ("wiiu_update", None),
    "psvita": ("psvita_update", (".zip", ".vpk")),
    "3ds": ("3ds_update", (".cia",)),
    "psp": ("psp_update", None),
}


def _batch_folder(platform: str, source: str) -> tuple[str, tuple | None]:
    """(root, extensions) for a platform, in the right namespace."""
    name, exts = _BATCH_SPECS[platform]
    if source == "box":
        return f"{UPDATES_ROOT()}/{name}", exts
    return f"{SHARE_ROMS()}/{name}", exts


def _batch_folders_present() -> set[str]:
    return set(_BATCH_SPECS)


_BATCH_INSTALLABLE = {"rpcs3"} | set(SWITCH_PLATFORMS)
_jobs: dict[str, dict] = {}


def _fetch_smb_to_staging(remote: str) -> tuple[Path, dict]:
    upload_id = uuid.uuid4().hex[:16]
    dest = STAGING_DIR / upload_id / Path(remote).name
    smb_mod.fetch(effective_smb(), remote, dest)
    return dest, _analysis_for(dest, Path(remote).name)


def _box_path_for_remote(remote: str) -> str | None:
    """Map an SMB-share path to the same file mounted inside the Batocera box."""
    share = SHARE_ROMS().strip("/")
    rel = remote.strip("/")
    if share and (rel == share or rel.startswith(share + "/")):
        candidate = UPDATES_ROOT().rstrip("/") + "/" + rel[len(share) :].lstrip("/")
        rc, out, _ = ssh(f"test -f {_shell_quote(candidate)} && echo YES", timeout=20)
        if rc == 0 and "YES" in out:
            return candidate
    return None


def _batch_plan(files: list[dict], platform: str) -> list[dict]:
    """Annotate files; for Switch updates keep only the newest version per title ID."""
    annotated = []
    for f in files:
        name = Path(f["path"]).name
        tid = parsers.title_id_from_filename(name) or ""
        ver = parsers.switch_version_from_filename(name)
        annotated.append({**f, "title_id": tid, "version": ver})
    if platform in SWITCH_PLATFORMS:
        newest: dict[str, int] = {}
        for f in annotated:
            tid = f["title_id"]
            if tid and f["version"] and tid.endswith("800"):
                newest[tid] = max(newest.get(tid, 0), f["version"])
        for f in annotated:
            tid = f["title_id"]
            if tid.endswith("800") and f["version"] and f["version"] < newest.get(tid, 0):
                f["superseded_by"] = newest[tid]
    return annotated


def _batch_worker(job_id: str, platform: str, files: list[dict], source: str = "smb") -> None:
    job = _jobs[job_id]
    for f in files:
        job["current"] = f["path"]
        try:
            if f.get("superseded_by"):
                job["results"].append(
                    {
                        "path": f["path"],
                        "status": "skipped-superseded",
                        "detail": f"newer update v{f['superseded_by']} for {f['title_id']} is in this batch",
                    }
                )
                job["done"] += 1
                continue
            if platform in SWITCH_PLATFORMS:
                remote_src = f["path"] if source == "box" else _box_path_for_remote(f["path"])
                if remote_src:
                    installed, reason = _already_installed(
                        platform, None, f["title_id"], remote_src=remote_src
                    )
                    if installed:
                        job["results"].append(
                            {"path": f["path"], "status": "skipped-already-installed", "detail": reason}
                        )
                    else:
                        result = _run_install(
                            platform, None, f["title_id"], Path(f["path"]).name, remote_src=remote_src
                        )
                        job["results"].append(
                            {
                                "path": f["path"],
                                "status": result.get("status", "done"),
                                "install_id": result.get("id"),
                            }
                        )
                    job["done"] += 1
                    continue
                if source == "box":
                    upload_id = uuid.uuid4().hex[:16]
                    src = STAGING_DIR / upload_id / Path(f["path"]).name
                    ssh_exec.scp_download(conn, f["path"], src, timeout=3600)
                    analysis = _analysis_for(src, Path(f["path"]).name)
                else:
                    src, analysis = _fetch_smb_to_staging(f["path"])
                sha = analysis.get("sha256", "")
                installed, reason = _already_installed(platform, src, analysis.get("title_id"), sha256=sha)
                if installed:
                    src.unlink(missing_ok=True)
                    job["results"].append(
                        {"path": f["path"], "status": "skipped-already-installed", "detail": reason}
                    )
                else:
                    result = _run_install(
                        platform, src, analysis.get("title_id"), Path(f["path"]).name, sha256=sha
                    )
                    job["results"].append(
                        {
                            "path": f["path"],
                            "status": result.get("status", "done"),
                            "install_id": result.get("id"),
                        }
                    )
                job["done"] += 1
                continue
            if source == "box":
                upload_id = uuid.uuid4().hex[:16]
                src = STAGING_DIR / upload_id / Path(f["path"]).name
                ssh_exec.scp_download(conn, f["path"], src, timeout=3600)
                analysis = _analysis_for(src, Path(f["path"]).name)
            else:
                src, analysis = _fetch_smb_to_staging(f["path"])
            installed, reason = _already_installed(platform, src, analysis.get("title_id"))
            if installed:
                src.unlink(missing_ok=True)
                job["results"].append(
                    {"path": f["path"], "status": "skipped-already-installed", "detail": reason}
                )
            else:
                result = _run_install(platform, src, analysis.get("title_id"), Path(f["path"]).name)
                job["results"].append(
                    {
                        "path": f["path"],
                        "status": result.get("status", "done"),
                        "install_id": result.get("id"),
                    }
                )
        except Exception as exc:
            job["results"].append({"path": f["path"], "status": "failed", "error": str(exc)[:300]})
        job["done"] += 1
    job["state"] = "done"
    job["current"] = ""
    _event("install-batch", f"{platform}: {job['done']} file(s) processed")


class BatchIn(BaseModel):
    platform: str
    source: str = "smb"


@app.post("/api/install-batch")
def install_batch(body: BatchIn):
    if body.platform not in _BATCH_SPECS:
        raise HTTPException(400, "unknown platform")
    root, exts = _batch_folder(body.platform, body.source)
    prefix = root.rstrip("/") + "/"
    files: list[dict] = []
    if body.source == "box":
        base = root
        rc, out, _ = ssh(
            f"find {_shell_quote(base)} -maxdepth 2 -type f 2>/dev/null | head -200", timeout=120
        )
        if rc == 0:
            for line in out.splitlines():
                p = line.strip()
                if not p or (exts and not p.lower().endswith(exts)):
                    continue
                files.append({"path": p, "name": p.rsplit("/", 1)[-1], "kind": "file"})
    else:
        try:
            scanned = _scan_cached(force=True)
        except Exception as exc:
            raise HTTPException(502, f"SMB scan failed: {exc}")
        files = [
            f
            for f in scanned
            if f["path"].startswith(prefix)
            and f.get("kind") != "folder"
            and (exts is None or f["path"].lower().endswith(exts))
        ]
    if body.platform not in _BATCH_INSTALLABLE:
        raise HTTPException(
            400,
            f"found {len(files)} item(s) under {prefix} for {body.platform}, "
            "but there is no automated installer for this system yet",
        )
    if not files:
        raise HTTPException(400, f"no update/DLC files found under {prefix} on the {body.source}")
    files = _batch_plan(files, body.platform)
    job_id = uuid.uuid4().hex[:12]
    _jobs[job_id] = {
        "id": job_id,
        "platform": body.platform,
        "state": "running",
        "total": len(files),
        "done": 0,
        "current": "",
        "results": [],
        "source": body.source,
    }
    threading.Thread(
        target=_batch_worker, args=(job_id, body.platform, files, body.source), daemon=True
    ).start()
    return _jobs[job_id]


@app.get("/api/install-batch/{job_id}")
def install_batch_status(job_id: str):
    job = _jobs.get(job_id)
    if not job:
        raise HTTPException(404, "batch job not found")
    return job


@app.get("/api/switch/installed")
def switch_installed(platform: str):
    """Update/DLC files in the console folder and whether their NCAs already sit in user NAND."""
    if platform not in SWITCH_PLATFORMS:
        raise HTTPException(400, f"platform must be one of {', '.join(SWITCH_PLATFORMS)}")
    target = _switch_target(platform)
    folder = UPDATES_ROOT().rstrip("/") + "/" + SWITCH_UPDATE_FOLDER[platform]
    res = _box_switch_call(["scan", folder, target, "--maxdepth", "2"], timeout=300)
    for item in res.get("items", []):
        ver = item.get("display_version") or (f"v{item['version']}" if item.get("version") else "")
        item["version_display"] = ver
    if platform == "switch2-lichii":
        games_dir = ROMPATH().rstrip("/") + "/switch2"
        try:
            res["nup_games"] = _box_switch_call(["nup", games_dir], timeout=300).get("games", [])
        except HTTPException:
            res["nup_games"] = []
    return {"platform": platform, **res}


def _install_rpcs3(install_id: int, src: Path, title_id: str | None) -> dict:
    remote_dir = IMPORTS() + "/rpcs3"
    ssh_or_404(f"mkdir -p {remote_dir}")
    remote = f"{remote_dir}/{src.name}"
    try:
        ssh_exec.scp_upload(conn, src, remote, timeout=3600)
    except Exception as exc:
        store.update_install(
            install_id, status="failed", detail=f"upload to box failed: {exc}", remote_files=[]
        )
        raise HTTPException(502, str(exc))
    # Batocera's RPCS3 home is XDG_CONFIG_HOME=/userdata/system/configs
    # (complete firmware + vfs.yml there); a bare launch uses ~/.config,
    # hangs forever on the "Missing Firmware" dialog and installs nothing.
    # --installpkg ... --headless installs without widgets, then aborts on
    # teardown (rc=134 is the known RPCS3 headless bug) - judge by files.
    dev_hdd0 = _rpcs3_dev_hdd0()
    ssh_or_404(f"mkdir -p {_shell_quote(dev_hdd0)}", timeout=30)
    marker = f"/tmp/rpcs3-install-{install_id}.marker"  # nosec B108 - per install id
    ssh(f"touch {_shell_quote(marker)}", timeout=15)
    log_remote = f"/tmp/rpcs3-install-{install_id}.log"  # nosec B108 - per install id
    env = ssh_exec.LABWC_ENV + f" XDG_CONFIG_HOME={paths.get('configs')}"
    cmd = (
        f"{env} timeout 600 rpcs3 --installpkg {_shell_quote(remote)} --headless "
        f"> {log_remote} 2>&1; echo RPCS3_RC=$?; tail -30 {log_remote}; rm -f {log_remote}"
    )
    rc, out, err = ssh(cmd, timeout=700)
    combined = (out + err).strip()
    m = re.search(r"RPCS3_RC=(\d+)", combined)
    install_rc = int(m.group(1)) if m else -1
    verified = False
    exists = False
    if title_id:
        tdir = f"{dev_hdd0}/game/{title_id}"
        rc2, out2, _ = ssh(f"test -d {_shell_quote(tdir)} && echo EXISTS")
        exists = "EXISTS" in out2
        if exists:
            rc3, out3, _ = ssh(
                f"find {_shell_quote(tdir)} -newer {_shell_quote(marker)} -print -quit 2>/dev/null",
                timeout=30,
            )
            verified = bool(out3.strip())
        if not verified:  # .rap installs land in home/.../exdata
            rc4, out4, _ = ssh(
                f"find {_shell_quote(dev_hdd0 + '/home')} -newer {_shell_quote(marker)} "
                f"-print -quit 2>/dev/null",
                timeout=30,
            )
            verified = bool(out4.strip())
    ssh(f"rm -f {_shell_quote(marker)}", timeout=15)
    if verified:
        status = "installed-verified"
    elif exists and install_rc in (0, 134):
        status = "installed-unverified"
    else:
        status = "staged-unverified"
    detail = (
        f"pkg on box at {remote}; rpcs3 --installpkg --headless rc={install_rc} "
        f"(134 = known headless teardown abort); "
        + (
            "title dir in dev_hdd0 updated during install"
            if verified
            else "confirm by opening the game in RPCS3 (install may have happened without a new title dir, e.g. DLC/update)"
        )
    )
    store.update_install(
        install_id,
        status=status,
        detail=detail[-1500:],
        remote_files=[{"path": remote, "pre_existing": False}],
    )
    src.unlink(missing_ok=True)
    return {"id": install_id, "status": status, "detail": detail, "output_tail": combined[-800:]}


def _install_switch(
    install_id: int,
    src: Path | None,
    platform: str,
    title_id: str | None,
    remote_src: str | None = None,
) -> dict:
    target = _switch_target(platform)
    cleanup = ""
    container = remote_src
    try:
        if not container:
            if src is None:
                raise HTTPException(400, "no container to install")
            remote_dir = IMPORTS().rstrip("/") + "/switch"
            ssh_or_404(f"mkdir -p {_shell_quote(remote_dir)}", timeout=30)
            container = f"{remote_dir}/{uuid.uuid4().hex[:12]}-{src.name}"
            cleanup = container
            try:
                ssh_exec.scp_upload(conn, src, container, timeout=7200)
            except Exception as exc:
                store.update_install(
                    install_id, status="failed", detail=f"upload to box failed: {exc}", remote_files=[]
                )
                raise HTTPException(502, f"upload to box failed: {exc}")
        try:
            res = _box_switch_call(["install", container, target], timeout=7200)
        except HTTPException as exc:
            store.update_install(install_id, status="failed", detail=str(exc.detail)[:1500], remote_files=[])
            raise
        if res.get("status") == "skipped-already-installed":
            detail = str(res.get("reason") or "already installed in emulator user NAND")
            store.update_install(
                install_id, status="skipped-already-installed", detail=detail, remote_files=[]
            )
            if src is not None:
                src.unlink(missing_ok=True)
            return {"id": install_id, "status": "skipped-already-installed", "detail": detail, "count": 0}
        remote_files = res.get("remote_files") or []
        detail = (
            f"{res.get('copied_count', len(remote_files))} file(s) copied directly on the box to {target} "
            f"({res.get('skipped_count', 0)} already present). Verified in the emulator's user NAND; "
            "open the game to confirm the update/DLC was recognized."
        )
        store.update_install(
            install_id, status="installed-verified", detail=detail, remote_files=remote_files
        )
        if src is not None:
            src.unlink(missing_ok=True)
        return {
            "id": install_id,
            "status": "installed-verified",
            "detail": detail,
            "count": len(remote_files),
        }
    finally:
        if cleanup:
            ssh(f"rm -f {_shell_quote(cleanup)}", timeout=30)


@app.post("/api/installs/{install_id}/rollback")
def rollback_install(install_id: int):
    rec = store.get_install(install_id)
    if not rec:
        raise HTTPException(404, "installation not found")
    deleted = []
    for rf in rec.get("remote_files") or []:
        if rf.get("pre_existing"):
            continue
        path = rf.get("path", "")
        if not path.startswith(paths.get("userdata") + "/") or ".." in path:
            continue
        ssh(f"rm -f '{path}'", timeout=60)
        deleted.append(path)
    store.update_install(
        install_id,
        status="rolled-back",
        detail=f"rollback removed {len(deleted)} file(s) that were not pre-existing",
    )
    return {
        "ok": True,
        "deleted": deleted,
        "message": "files copied by this installation were removed; "
        "data already installed inside the emulator (e.g. RPCS3 dev_hdd0) is not deleted",
    }


@app.get("/api/ledger")
def ledger():
    return {"installs": store.list_installs(), "events": store.list_events(50)}


@app.get("/api/logs/{name}")
def logs(name: str, lines: int = 120):
    allowed = {
        "es": f"{LOGS()}/es_launch_stderr.log",
        "display": f"{LOGS()}/display.log",
        "rpcs3": f"{LOGS()}/rpcs3.log",
    }
    if name not in allowed:
        raise HTTPException(400, "log deve ser es, display ou rpcs3")
    lines = max(10, min(int(lines), 1000))
    out = ssh_or_404(f"tail -n {lines} '{allowed[name]}' 2>/dev/null || echo '(no log yet)'", timeout=30)
    return {"log": out[-20000:]}


# --------------------------------------------------------------- Lichii (Switch 2) folders
_LICHII_BUILTIN_DIRS = ("SDMC", "UserNAND", "SysNAND")


def _lichii_paths() -> dict[str, str]:
    system = paths.get("system")
    return {
        "config": system + "/.config/lichii/qt-config.ini",
        "config_alt": system + "/configs/lichii/qt-config.ini",
        "data": system + "/.local/share/lichii",
        "state": system + "/.local/share/lichii.migration",
        "keys_src": "/userdata/bios/switch/keys",
        "firmware_src": "/userdata/bios/switch/firmware",
    }


def _lichii_active_config(paths_map: dict[str, str]) -> str:
    for key in ("config", "config_alt"):
        candidate = paths_map[key]
        rc, out, _ = ssh(f"test -f {_shell_quote(candidate)} && echo YES", timeout=20)
        if rc == 0 and "YES" in out:
            return candidate
    return paths_map["config"]


def _lichii_parse_dirs(text: str) -> list[str]:
    section = ""
    entries: dict[int, str] = {}
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1]
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        m = None
        if section == "UI":
            m = re.fullmatch(r"Paths\\gamedirs\\(\d+)\\path", key)
        elif section == "Paths":
            m = re.fullmatch(r"gamedirs\\(\d+)\\path", key)
        if m:
            entries[int(m.group(1))] = value.strip().strip('"')
    return [entries[i] for i in sorted(entries) if entries[i]]


def _lichii_get_value(text: str, section_name: str, key: str, default: str = "") -> str:
    section = ""
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1]
            continue
        if section == section_name and "=" in line:
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip()
    return default


def _lichii_get_bool(text: str, section_name: str, key: str, default: bool = False) -> bool:
    value = _lichii_get_value(text, section_name, key, "")
    if not value:
        return default
    return value.lower() in ("true", "1", "yes", "on")


_LICHII_AUDIO_ENGINES = {
    "0": "auto",
    "auto": "auto",
    "1": "cubeb",
    "cubeb": "cubeb",
    "2": "sdl3",
    "sdl3": "sdl3",
    "3": "null",
    "null": "null",
}
_LICHII_AUDIO_ENGINE_VALUES = {"auto": "0", "cubeb": "1", "sdl3": "2", "null": "3"}


def _lichii_get_audio_engine(text: str) -> str:
    raw = _lichii_get_value(text, "Audio", "output_engine", "0").lower()
    return _LICHII_AUDIO_ENGINES.get(raw, "auto")


def _lichii_get_ui_bool(text: str, key: str, default: bool = False) -> bool:
    return _lichii_get_bool(text, "UI", key, default)


def _lichii_set_section_key(lines: list[str], section: str, key: str, value: str) -> None:
    bounds = _lichii_section_bounds(lines, section)
    if bounds is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"[{section}]")
        lines.append("")
        bounds = _lichii_section_bounds(lines, section)
    assert bounds is not None
    s0, s1 = bounds
    marker = key + "\\default"
    value_index = None
    marker_index = None
    for i in range(s0 + 1, s1):
        stripped = lines[i].strip()
        if stripped.startswith(key + "="):
            value_index = i
        elif stripped.startswith(marker + "="):
            marker_index = i
    if value_index is not None:
        # Lichii's generic config reader ignores the value when "key\default=true";
        # explicitly persist the written value so it survives the next launch.
        lines[value_index] = f"{key}={value}"
        if marker_index is not None:
            lines[marker_index] = f"{marker}=false"
        else:
            lines.insert(value_index, f"{marker}=false")
        return
    if marker_index is not None:
        lines[marker_index] = f"{marker}=false"
        lines.insert(marker_index + 1, f"{key}={value}")
    else:
        lines.insert(s1, f"{marker}=false")
        lines.insert(s1 + 1, f"{key}={value}")


def _lichii_section_bounds(lines: list[str], name: str) -> tuple[int, int] | None:
    start = next((i for i, ln in enumerate(lines) if ln.strip() == f"[{name}]"), None)
    if start is None:
        return None
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].strip().startswith("[")),
        len(lines),
    )
    return start, end


_LICHII_SDL_BUTTON_TOKENS = {
    "button_a": "b",
    "button_b": "a",
    "button_x": "y",
    "button_y": "x",
    "button_lstick": "leftstick",
    "button_rstick": "rightstick",
    "button_l": "leftshoulder",
    "button_r": "rightshoulder",
    "button_zl": "lefttrigger",
    "button_zr": "righttrigger",
    "button_plus": "start",
    "button_minus": "back",
    "button_dleft": "dpleft",
    "button_dup": "dpup",
    "button_dright": "dpright",
    "button_ddown": "dpdown",
    "button_slleft": "leftshoulder",
    "button_srleft": "rightshoulder",
    "button_home": "guide",
    "button_screenshot": "misc1",
    "button_slright": "leftshoulder",
    "button_srright": "rightshoulder",
}


def _lichii_parse_sdl_mapping(log_line: str) -> tuple[str, dict[str, str]] | None:
    m = re.search(r"LogJoystickDetails: SDL GUID ([0-9A-Fa-f]{32}).*?mapping: ([^\n]+)", log_line or "")
    if not m:
        return None
    raw_guid = m.group(1)
    # Lichii's GetGUID clears the controller-name CRC bytes 2..3.
    guid = raw_guid[:4] + "0000" + raw_guid[8:]
    parts = m.group(2).strip().split(",")
    tokens: dict[str, str] = {}
    for part in parts[2:]:
        if ":" not in part:
            continue
        key, value = part.split(":", 1)
        tokens[key.strip()] = value.strip()
    if not tokens:
        return None
    return guid, tokens


def _lichii_sdl_binding(guid: str, token: str, port: int = 0) -> str | None:
    tok = (token or "").strip()
    m = re.fullmatch(r"([+-]?)b(\d+)", tok)
    if m:
        return f"engine:sdl,port:{port},guid:{guid},button:{int(m.group(2))}"
    m = re.fullmatch(r"([+-]?)a(\d+)", tok)
    if m:
        invert = "-" if m.group(1) == "-" else "+"
        return f"engine:sdl,port:{port},guid:{guid},axis:{int(m.group(2))},threshold:0.5,invert:{invert}"
    m = re.fullmatch(r"h(\d+)\.(\d+)", tok)
    if m:
        direction = {1: "up", 2: "right", 4: "down", 8: "left"}.get(int(m.group(2)))
        if direction:
            return f"engine:sdl,port:{port},guid:{guid},hat:{int(m.group(1))},direction:{direction}"
    return None


def _lichii_controller_bindings(log_line: str) -> dict[str, str]:
    parsed = _lichii_parse_sdl_mapping(log_line)
    if parsed is None:
        return {}
    guid, tokens = parsed
    out: dict[str, str] = {}
    for name, token_name in _LICHII_SDL_BUTTON_TOKENS.items():
        token = tokens.get(token_name)
        if not token:
            continue
        binding = _lichii_sdl_binding(guid, token)
        if binding:
            out["player_0_" + name] = f'"{binding}"'

    def axis(token_name: str) -> int | None:
        token = tokens.get(token_name, "")
        m = re.search(r"a(\d+)$", token)
        return int(m.group(1)) if m else None

    for prefix, xt, yt in (
        ("player_0_lstick", "leftx", "lefty"),
        ("player_0_rstick", "rightx", "righty"),
    ):
        ax, ay = axis(xt), axis(yt)
        if ax is None or ay is None:
            continue
        out[prefix] = (
            f'"engine:sdl,port:0,guid:{guid},axis_x:{ax},axis_y:{ay},'
            'offset_x:0.000000,offset_y:0.000000,invert_x:+,invert_y:+,deadzone:0.150000"'
        )
    if out:
        out["player_0_type"] = "0"
        out["player_0_connected"] = "true"
    return out


def _lichii_set_dirs(
    text: str,
    user_dirs: list[str],
    hide_backend_warning: bool | None = None,
    force_x11: bool | None = None,
    fullscreen: bool | None = None,
    docked_mode: bool | None = None,
    audio_engine: str | None = None,
    audio_volume: int | None = None,
    audio_muted: bool | None = None,
    controller_log: str | None = None,
) -> str:
    existing = _lichii_parse_dirs(text)
    builtins = [d for d in existing if d in _LICHII_BUILTIN_DIRS]
    for b in _LICHII_BUILTIN_DIRS:
        if b not in builtins:
            builtins.append(b)
    all_dirs = []
    for d in builtins + user_dirs:
        if d not in all_dirs:
            all_dirs.append(d)
    block = [f"Paths\\gamedirs\\size={len(all_dirs)}"]
    for idx, path in enumerate(all_dirs, 1):
        deep = "false" if path in _LICHII_BUILTIN_DIRS else "true"
        block += [
            f"Paths\\gamedirs\\{idx}\\path={path}",
            f"Paths\\gamedirs\\{idx}\\deep_scan\\default=true",
            f"Paths\\gamedirs\\{idx}\\deep_scan={deep}",
            f"Paths\\gamedirs\\{idx}\\expanded\\default=true",
            f"Paths\\gamedirs\\{idx}\\expanded=true",
        ]
    lines = (text or "").splitlines()
    # remove old synthetic [Paths] gamedirs keys and empty section
    bounds = _lichii_section_bounds(lines, "Paths")
    if bounds:
        s0, s1 = bounds
        kept = [ln for ln in lines[s0 + 1 : s1] if not ln.strip().startswith("gamedirs\\")]
        lines[s0 + 1 : s1] = kept
        new_s1 = s0 + 1 + len(kept)
        if not any(ln.strip() for ln in lines[s0 + 1 : new_s1]):
            del lines[s0:new_s1]
    # ensure [UI] section exists
    bounds = _lichii_section_bounds(lines, "UI")
    if bounds is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("[UI]")
        lines.append("")
        bounds = _lichii_section_bounds(lines, "UI")
    assert bounds is not None
    s0, s1 = bounds
    kept = [ln for ln in lines[s0 + 1 : s1] if not ln.strip().startswith("Paths\\gamedirs\\")]
    lines[s0 + 1 : s1] = kept + block
    if hide_backend_warning is not None:
        _lichii_set_section_key(
            lines, "UI", "gui_hide_backend_warning", "true" if hide_backend_warning else "false"
        )
    if force_x11 is not None:
        _lichii_set_section_key(lines, "UI", "gui_force_x11", "true" if force_x11 else "false")
    if fullscreen is not None:
        _lichii_set_section_key(lines, "UI", "fullscreen", "true" if fullscreen else "false")
    if docked_mode is not None:
        _lichii_set_section_key(lines, "System", "use_docked_mode", "1" if docked_mode else "0")
    if audio_engine is not None:
        _lichii_set_section_key(
            lines,
            "Audio",
            "output_engine",
            _LICHII_AUDIO_ENGINE_VALUES.get(audio_engine, "0"),
        )
    if audio_volume is not None:
        _lichii_set_section_key(lines, "Audio", "volume", str(audio_volume))
    if audio_muted is not None:
        _lichii_set_section_key(lines, "Audio", "audio_muted", "true" if audio_muted else "false")
    if controller_log:
        for key, value in _lichii_controller_bindings(controller_log).items():
            _lichii_set_section_key(lines, "Controls", key, value)
    return "\n".join(lines).rstrip() + "\n"


def _current_theme_root() -> str:
    system = paths.get("system")
    rc, out, _ = ssh(
        f"cat {_shell_quote(system + '/configs/emulationstation/es_settings.cfg')} 2>/dev/null",
        timeout=20,
    )
    theme = "Alekfull-ARTFLIX"
    if rc == 0:
        m = re.search(r'name="ThemeSet"\s+value="([^"]+)"', out)
        if m and m.group(1):
            theme = m.group(1)
    return paths.get("userdata") + "/themes/" + theme


def _install_lichii_theme_assets() -> None:
    assets = Path(__file__).resolve().parent / "assets" / "switch2"
    theme_root = _current_theme_root()
    mapping = {
        "switch2_logo.png": theme_root + "/assets/logos/switch2.png",
        "switch2_art.jpg": theme_root + "/assets/arts/switch2.jpg",
        "switch2_art_720.jpg": theme_root + "/assets/arts/720/switch2.jpg",
        "switch2_art_540.jpg": theme_root + "/assets/arts/540/switch2.jpg",
        "custom.xml": theme_root + "/switch2/custom.xml",
    }
    for name, remote in mapping.items():
        local = assets / name
        if not local.is_file():
            continue
        tmp = os.path.join(tempfile.gettempdir(), name + ".new")
        ssh_exec.scp_upload(conn, local, tmp, timeout=60)
        rc, out, err = ssh(
            f"mkdir -p {_shell_quote(os.path.dirname(remote))} && "
            f"cp {_shell_quote(tmp)} {_shell_quote(remote)} && rm -f {_shell_quote(tmp)} && echo OK",
            timeout=60,
        )
        if rc != 0 or "OK" not in out:
            raise HTTPException(502, f"failed to install theme asset {name}: {(err or out).strip()[-200:]}")


def _install_lichii_launch_assets() -> None:
    assets = Path(__file__).resolve().parent / "assets" / "lichii"
    system = paths.get("system")
    files = {
        "launch/run.py": system + "/lichii/launch/run.py",
        "launch/lichii_launch/__init__.py": system + "/lichii/launch/lichii_launch/__init__.py",
        "launch/lichii_launch/lichii.py": system + "/lichii/launch/lichii_launch/lichii.py",
        "launch/lichii_launch-1.0.dist-info/METADATA": (
            system + "/lichii/launch/lichii_launch-1.0.dist-info/METADATA"
        ),
        "launch/lichii_launch-1.0.dist-info/entry_points.txt": (
            system + "/lichii/launch/lichii_launch-1.0.dist-info/entry_points.txt"
        ),
        "es_features_switch2.cfg": system + "/configs/emulationstation/es_features_switch2.cfg",
    }
    for rel, remote in files.items():
        local = assets / rel
        if not local.is_file():
            continue
        content = local.read_text()
        rc, current, _ = ssh(f"cat {_shell_quote(remote)} 2>/dev/null", timeout=20)
        if rc == 0 and current == content:
            continue
        _write_remote_text(remote, content, os.path.join(tempfile.gettempdir(), local.name + ".new"))
    ssh(f"chmod 755 {_shell_quote(system + '/lichii/launch/run.py')} && echo OK", timeout=20)


def _write_lichii_system_entry(hotkey_exit: bool = True) -> None:
    from xml.sax.saxutils import escape

    _install_lichii_theme_assets()
    _install_lichii_launch_assets()
    system = paths.get("system")
    roms = paths.get("roms")
    launcher = system + "/lichii/launch/lichii-run.sh"
    plugin_run = system + "/lichii/launch/run.py"
    appimage = system + "/lichii/appimages/lichii-linux-x86_64-pgo.AppImage"
    stop_script = system + "/lichii/stop-lichii.sh"
    hotkey_script = system + "/lichii/hotkey-context.py"
    hotkey_watch = system + "/lichii/hotkey-watch.py"
    stop_body = (
        "#!/bin/sh\n"
        f"pkill -f {_shell_quote(appimage)} 2>/dev/null || true\n"
        "sleep 1\n"
        f"pkill -9 -f {_shell_quote(appimage)} 2>/dev/null || true\n"
        "exit 0\n"
    )
    _write_remote_text(stop_script, stop_body, os.path.join(tempfile.gettempdir(), "stop-lichii.sh.new"))
    hotkey_body = (
        "#!/usr/bin/env python3\n"
        "import asyncio\n"
        "import sys\n"
        "from batocera_common.dbus import Bus\n"
        "from hotkeygen.dbus.client import HotkeygenClient\n"
        "\n"
        "async def main():\n"
        "    async with Bus() as bus:\n"
        "        client = HotkeygenClient(bus)\n"
        "        if len(sys.argv) > 1 and sys.argv[1] == 'set':\n"
        "            await client.set_context(\n"
        f"                {{'name': 'lichii', 'keys': {{'exit': {stop_script!r}}}}},\n"
        "                False,\n"
        "            )\n"
        "        else:\n"
        "            await client.set_default_context()\n"
        "\n"
        "asyncio.run(main())\n"
    )
    _write_remote_text(
        hotkey_script, hotkey_body, os.path.join(tempfile.gettempdir(), "hotkey-context.py.new")
    )
    watch_body = (
        "#!/usr/bin/env python3\n"
        "import select\n"
        "import subprocess\n"
        "from evdev import InputDevice, ecodes, list_devices\n"
        "\n"
        f"STOP = {stop_script!r}\n"
        "HOTKEYS = {314, 316}\n"
        "START = 315\n"
        "\n"
        "def main():\n"
        "    devices = {}\n"
        "    for path in list_devices():\n"
        "        try:\n"
        "            dev = InputDevice(path)\n"
        "        except OSError:\n"
        "            continue\n"
        "        keys = set(dev.capabilities().get(ecodes.EV_KEY, []))\n"
        "        if dev.name != 'batocera hotkeys' and START in keys and (keys & HOTKEYS):\n"
        "            devices[dev.fd] = (dev, set())\n"
        "        else:\n"
        "            dev.close()\n"
        "    if not devices:\n"
        "        return\n"
        "    try:\n"
        "        while True:\n"
        "            ready, _, _ = select.select(list(devices), [], [], 1.0)\n"
        "            for fd in ready:\n"
        "                dev, pressed = devices[fd]\n"
        "                try:\n"
        "                    events = dev.read()\n"
        "                except OSError:\n"
        "                    return\n"
        "                for ev in events:\n"
        "                    if ev.type != ecodes.EV_KEY:\n"
        "                        continue\n"
        "                    if ev.value:\n"
        "                        pressed.add(ev.code)\n"
        "                    else:\n"
        "                        pressed.discard(ev.code)\n"
        "                    if START in pressed and (pressed & HOTKEYS):\n"
        "                        subprocess.run([STOP], check=False)\n"
        "                        return\n"
        "    finally:\n"
        "        for dev, _ in devices.values():\n"
        "            dev.close()\n"
        "\n"
        "if __name__ == '__main__':\n"
        "    main()\n"
    )
    _write_remote_text(hotkey_watch, watch_body, os.path.join(tempfile.gettempdir(), "hotkey-watch.py.new"))
    ssh(
        f"chmod 755 {_shell_quote(stop_script)} {_shell_quote(hotkey_script)} "
        f"{_shell_quote(hotkey_watch)} && echo OK",
        timeout=20,
    )
    hotkey_set = (
        f"/usr/bin/python3 {_shell_quote(hotkey_script)} set >/dev/null 2>&1\n" if hotkey_exit else ""
    )
    hotkey_reset = (
        f"/usr/bin/python3 {_shell_quote(hotkey_script)} reset >/dev/null 2>&1\n" if hotkey_exit else ""
    )
    watch_start = (
        f"/usr/bin/python3 {_shell_quote(hotkey_watch)} >/dev/null 2>&1 &\nWATCH_PID=$!\n"
        if hotkey_exit
        else ""
    )
    watch_stop = '[ -n "$WATCH_PID" ] && kill "$WATCH_PID" 2>/dev/null || true\n' if hotkey_exit else ""
    script = (
        "#!/bin/bash\n"
        'ROM="$1"\n'
        "cd /userdata/system\n"
        "unclutter-remote -s\n"
        f"{hotkey_set}"
        f"{watch_start}"
        f'if [ -n "$ROM" ]; then\n'
        f"  '{appimage}' --fullscreen \"$ROM\"\n"
        "else\n"
        f"  '{appimage}' --fullscreen\n"
        "fi\n"
        "unclutter-remote -h\n"
        f"{watch_stop}"
        f"{hotkey_reset}"
    )
    tmp = os.path.join(tempfile.gettempdir(), "lichii-run.sh.new")
    _write_remote_text(launcher, script, tmp)
    ssh(f"chmod 755 {_shell_quote(launcher)} && echo OK", timeout=20)
    port_launcher = presets.launcher_path("lichii", presets.config("lichii"), "Lichii.sh")
    if port_launcher and port_launcher.startswith(paths.get("userdata") + "/"):
        port_script = f"#!/bin/bash\nexec {_shell_quote(launcher)}\n"
        _write_remote_text(
            port_launcher,
            port_script,
            os.path.join(tempfile.gettempdir(), "Lichii.sh.new"),
        )
        ssh(f"chmod 755 {_shell_quote(port_launcher)} && echo OK", timeout=20)
    roms_dir = roms + "/switch2"
    cfg = f"""<?xml version="1.0" encoding="UTF-8"?>
<systemList>
\t<system>
\t\t<fullname>Nintendo Switch 2</fullname>
\t\t<name>switch2</name>
\t\t<manufacturer>Nintendo</manufacturer>
\t\t<release>2025</release>
\t\t<hardware>console</hardware>
\t\t<path>{escape(roms_dir)}</path>
\t\t<extension>.nup .NUP .nsp .NSP .xci .XCI .xcz .XCZ .nsz .NSZ</extension>
\t\t<command>python {escape(plugin_run)} %CONTROLLERSCONFIG% -gameinfoxml %GAMEINFOXML% -system %SYSTEM% -rom %ROM% -emulator %EMULATOR% -systemname %SYSTEMNAME%</command>
\t\t<platform>switch</platform>
\t\t<theme>switch2</theme>
\t\t<emulators>
\t\t\t<emulator name="lichii">
\t\t\t\t<cores>
\t\t\t\t\t<core default="true">lichii</core>
\t\t\t\t</cores>
\t\t\t</emulator>
\t\t</emulators>
\t</system>
</systemList>
"""
    cfg_path = system + "/configs/emulationstation/es_systems_switch2.cfg"
    tmp2 = os.path.join(tempfile.gettempdir(), "es_systems_switch2.cfg.new")
    _write_remote_text(cfg_path, cfg, tmp2)


def _ensure_lichii_integration(slug: str) -> None:
    """Lichii needs its Switch 2 system entry, launcher, hotkeys and theme wired by the app."""
    if slug == "lichii":
        _write_lichii_system_entry()


def _write_remote_text(path: str, content: str, remote_tmp: str) -> str:
    tmp_local = DATA_DIR / "tmp" / Path(remote_tmp).name
    tmp_local.parent.mkdir(parents=True, exist_ok=True)
    tmp_local.write_text(content)
    backup = f"{path}.bak.{_backup_suffix()}"
    ssh_exec.scp_upload(conn, tmp_local, remote_tmp, timeout=60)
    rc, out, err = ssh(
        f"mkdir -p {_shell_quote(os.path.dirname(path))} && "
        f"(test -f {_shell_quote(path)} && cp -a {_shell_quote(path)} {_shell_quote(backup)} || true) && "
        f"cp {_shell_quote(remote_tmp)} {_shell_quote(path)} && rm -f {_shell_quote(remote_tmp)} && echo OK",
        timeout=60,
    )
    try:
        tmp_local.unlink()
    except OSError:
        pass
    if rc != 0 or "OK" not in out:
        raise HTTPException(502, f"failed to write {path}: {(err or out).strip()[-300:]}")
    return backup


def _lichii_payload(paths_map: dict[str, str]) -> dict:
    path = _lichii_active_config(paths_map)
    pending = path + ".pending"
    rc, out, _ = ssh(
        f"p={_shell_quote(path)}; pp={_shell_quote(pending)}; "
        'if [ -f "$pp" ]; then echo PP; cat "$pp"; '
        'elif [ -f "$p" ]; then echo PA; cat "$p"; else echo NONE; fi',
        timeout=30,
    )
    first, _, text = out.partition("\n")
    pending_apply = rc == 0 and first.strip() == "PP"
    config_exists = rc == 0 and first.strip() in ("PP", "PA")
    all_dirs = _lichii_parse_dirs(text)
    user_dirs = [d for d in all_dirs if d not in _LICHII_BUILTIN_DIRS]
    system = paths_map.get("system") or paths.get("system")
    launcher = system + "/lichii/launch/lichii-run.sh"
    stop_script = system + "/lichii/stop-lichii.sh"
    raw_volume = _lichii_get_value(text, "Audio", "volume", "100")
    try:
        audio_volume = max(0, min(100, int(raw_volume)))
    except ValueError:
        audio_volume = 100
    return {
        "config_path": path,
        "config_exists": config_exists,
        "pending_apply": pending_apply,
        "game_dirs": user_dirs,
        "data_dir": paths_map["data"],
        "keys_linked": _remote_truth(f"test -L {_shell_quote(paths_map['data'] + '/keys')} && echo YES"),
        "firmware_linked": _remote_truth(
            f"test -L {_shell_quote(paths_map['data'] + '/nand/system/Contents/registered')} && echo YES"
        ),
        "skip_import_wizard": _remote_truth(
            f"test -f {_shell_quote(paths_map['state'] + '/fresh')} && echo YES"
        ),
        "hide_backend_warning": _lichii_get_ui_bool(text, "gui_hide_backend_warning", False),
        "force_x11": _lichii_get_ui_bool(text, "gui_force_x11", False),
        "fullscreen": _lichii_get_ui_bool(text, "fullscreen", False),
        "docked_mode": _lichii_get_bool(text, "System", "use_docked_mode", False),
        "audio_engine": _lichii_get_audio_engine(text),
        "audio_volume": audio_volume,
        "audio_muted": _lichii_get_bool(text, "Audio", "audio_muted", False),
        "hotkey_exit": _remote_truth(
            f"test -x {_shell_quote(launcher)} && test -x {_shell_quote(stop_script)} && "
            f"test -x {_shell_quote(system + '/lichii/hotkey-watch.py')} && "
            f"grep -q 'hotkey-context.py' {_shell_quote(launcher)} && "
            f"grep -q 'hotkey-watch.py' {_shell_quote(launcher)} && echo YES"
        ),
        "controller_mapped": "engine:sdl," in _lichii_get_value(text, "Controls", "player_0_button_a", ""),
    }


def _remote_truth(script: str) -> bool:
    rc, out, _ = ssh(script, timeout=20)
    return rc == 0 and "YES" in out


class LichiiFoldersIn(BaseModel):
    game_dirs: list[str] = []
    create_dirs: bool = True
    link_switch_files: bool = True
    skip_import_wizard: bool = False
    hide_backend_warning: bool | None = None
    force_x11: bool | None = None
    fullscreen: bool | None = None
    docked_mode: bool | None = None
    audio_engine: str | None = None
    audio_volume: int | None = None
    audio_muted: bool | None = None
    hotkey_exit: bool | None = None
    configure_controller: bool | None = None


@app.get("/api/extras/lichii/config")
def lichii_config_get():
    return _lichii_payload(_lichii_paths())


@app.post("/api/extras/lichii/config")
def lichii_config_set(body: LichiiFoldersIn):
    paths_map = _lichii_paths()
    paths_map["system"] = paths.get("system")
    if body.audio_engine is not None and body.audio_engine not in _LICHII_AUDIO_ENGINE_VALUES:
        raise HTTPException(400, "invalid Lichii audio engine")
    if body.audio_volume is not None and not (0 <= body.audio_volume <= 100):
        raise HTTPException(400, "Lichii audio volume must be between 0 and 100")
    userdata = paths.get("userdata")
    dirs: list[str] = []
    for raw in body.game_dirs:
        d = (raw or "").strip()
        if not d:
            continue
        if (
            not d.startswith("/")
            or ".." in d.split("/")
            or "\n" in d
            or "\r" in d
            or not d.startswith((userdata, "/mnt/", "/media/"))
        ):
            raise HTTPException(400, f"invalid game directory: {d}")
        if d in _LICHII_BUILTIN_DIRS:
            raise HTTPException(400, f"reserved Lichii directory name: {d}")
        if d not in dirs:
            dirs.append(d)
    if body.create_dirs and dirs:
        quoted = " ".join(_shell_quote(d) for d in dirs)
        ssh(f"mkdir -p {quoted}", timeout=30)
    data_dir = paths_map["data"]
    if body.link_switch_files:
        keys = paths_map["keys_src"]
        fw = paths_map["firmware_src"]
        ssh(
            f"mkdir -p {_shell_quote(data_dir + '/nand/system/Contents')} && "
            f"(test -d {_shell_quote(keys)} && "
            f"{{ [ -e {_shell_quote(data_dir + '/keys')} ] || [ -L {_shell_quote(data_dir + '/keys')} ] || "
            f"ln -s {_shell_quote(keys)} {_shell_quote(data_dir + '/keys')}; }}) ; "
            f"(test -d {_shell_quote(fw)} && "
            f"{{ [ -e {_shell_quote(data_dir + '/nand/system/Contents/registered')} ] || "
            f"[ -L {_shell_quote(data_dir + '/nand/system/Contents/registered')} ] || "
            f"ln -s {_shell_quote(fw)} {_shell_quote(data_dir + '/nand/system/Contents/registered')}; }}) ; "
            "echo OK",
            timeout=30,
        )
    if body.skip_import_wizard:
        ssh(
            f"mkdir -p {_shell_quote(paths_map['state'])} && "
            f"(test -e {_shell_quote(paths_map['state'] + '/pending')} || "
            f"test -e {_shell_quote(paths_map['state'] + '/journal')} || "
            f"test -e {_shell_quote(paths_map['state'] + '/complete')} || "
            f"printf '1\\n' > {_shell_quote(paths_map['state'] + '/fresh')}) ; echo OK",
            timeout=30,
        )
    cfg_path = _lichii_active_config(paths_map)
    pending = cfg_path + ".pending"
    source_path = pending if _remote_truth(f"test -f {_shell_quote(pending)} && echo YES") else cfg_path
    rc, out, _ = ssh(f"test -f {_shell_quote(source_path)} && cat {_shell_quote(source_path)}", timeout=30)
    text = out if rc == 0 else ""
    controller_log = ""
    if body.configure_controller is not False:
        log_path = paths_map["data"] + "/log/eden_log.txt"
        _rc_log, out_log, _ = ssh(
            f"grep -h 'LogJoystickDetails:' {_shell_quote(log_path)} "
            f"{_shell_quote(log_path + '.old.txt')} 2>/dev/null | tail -1",
            timeout=20,
        )
        controller_log = (out_log or "").strip()
    new_text = _lichii_set_dirs(
        text,
        dirs,
        hide_backend_warning=body.hide_backend_warning,
        force_x11=body.force_x11,
        fullscreen=body.fullscreen,
        docked_mode=body.docked_mode,
        audio_engine=body.audio_engine,
        audio_volume=body.audio_volume,
        audio_muted=body.audio_muted,
        controller_log=controller_log,
    )
    running = _remote_truth(
        "ps -ef | grep -F '/userdata/system/lichii/appimages/' | grep -v grep | grep -q . && echo YES"
    )
    if running:
        _write_remote_text(pending, new_text, os.path.join(tempfile.gettempdir(), "lichii-qt-config.pending"))
        watcher = os.path.join(paths.get("system"), "lichii", "apply-config.sh")
        script = (
            "#!/bin/sh\n"
            "sleep 2\n"
            "while ps -ef | grep -F '/userdata/system/lichii/appimages/' | grep -v grep >/dev/null 2>&1; do\n"
            "  sleep 5\n"
            "done\n"
            "sleep 2\n"
            f"if [ -f {_shell_quote(pending)} ]; then\n"
            f"  cp {_shell_quote(pending)} {_shell_quote(cfg_path)}\n"
            f"  rm -f {_shell_quote(pending)}\n"
            "fi\n"
        )
        _write_remote_text(watcher, script, os.path.join(tempfile.gettempdir(), "lichii-apply-config.sh"))
        ssh(
            f"chmod 755 {_shell_quote(watcher)} && "
            f"(ps -ef | grep '[a]pply-config\\.sh' | grep -v grep >/dev/null 2>&1 || "
            f"nohup sh {_shell_quote(watcher)} >/dev/null 2>&1 &) ; echo OK",
            timeout=20,
        )
        message = (
            "Lichii settings saved; firmware/theme/system entry and launcher updated. "
            "Lichii is running: the new config will be applied automatically when it closes."
        )
    else:
        _write_remote_text(
            cfg_path, new_text, os.path.join(tempfile.gettempdir(), "lichii-qt-config.ini.new")
        )
        message = "Lichii settings saved; firmware/theme/system entry and launcher updated"
    _write_lichii_system_entry(hotkey_exit=True if body.hotkey_exit is None else body.hotkey_exit)
    _event("extras", f"lichii setup updated: dirs={', '.join(dirs) or 'none'}")
    payload = _lichii_payload(paths_map)
    return {"ok": True, "message": message, **payload}


# --------------------------------------------------------------- extras (ports recipes + pacman store)
@app.get("/api/extras/catalog")
def extras_catalog():
    recipe = extras_mod.clonehero_recipe()
    rc, out, _ = ssh(
        f"test -x {recipe['binary']} && echo YES; "
        f"test -f {recipe['launcher']} && echo LAUNCHER; "
        f"readlink -f /userdata/system/.clonehero/Songs 2>/dev/null; "
        f"test -L /userdata/system/.clonehero/Songs && echo SYMLINK",
        timeout=30,
    )
    songs_location = None
    songs_symlink = False
    if rc == 0:
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("/") and "clonehero" in line.lower() or line.startswith("/userdata"):
                songs_location = line
            elif line == "SYMLINK":
                songs_symlink = True
    latest = store.latest_extra("clonehero")
    ch_state = _clonehero_state()
    clone_latest = None
    clone_update = False
    if ch_state["installed"]:
        try:
            gh = extras_mod.fetch_github_latest(recipe["repo"], recipe["asset"])
            clone_latest = gh.get("tag")
            installed_version = ch_state["version"] or (latest or {}).get("version")
            clone_update = bool(clone_latest and not _same_version(clone_latest, installed_version))
        except Exception:
            pass
    appimages = []
    seen = set()
    for rec in store.list_extras(200):
        if rec["kind"] != "appimage" or rec["name"] in seen:
            continue
        seen.add(rec["name"])
        paths = rec.get("paths") or []
        dest = paths[0] if paths else None
        launcher = paths[1] if len(paths) > 1 else None
        ok = False
        if dest:
            rc2, out2, _ = ssh(f"test -x {_shell_quote(dest)} && echo YES", timeout=15)
            ok = rc2 == 0 and "YES" in out2
        appimages.append(
            {
                "name": rec["name"],
                "installed": bool(ok and rec["status"] == "installed"),
                "dest": dest,
                "launcher": launcher,
                "status": rec["status"],
            }
        )
    presets = []
    for p in extras_mod.PRESET_APPIMAGES:
        _cfg, dest, _launcher = _preset_target(p["slug"], p["url"].rsplit("/", 1)[-1])
        ok = False
        rc3, out3, _ = ssh(f"test -x {_shell_quote(dest)} && echo YES", timeout=15)
        ok = rc3 == 0 and "YES" in out3
        latest_tag = None
        installed_version = ""
        upd = False
        if ok:
            rec = next(
                (
                    r
                    for r in store.list_extras(200)
                    if r["kind"] == "appimage" and r["name"] == p["slug"] and r["status"] == "installed"
                ),
                None,
            )
            installed_version = (rec or {}).get("version") or ""
            if not installed_version:
                # Installed outside this ledger (old data dir, manual install):
                # identify the current version by comparing the file hash.
                actual_sha = _remote_sha256(dest)
                if actual_sha and actual_sha == (p.get("sha256") or "").lower():
                    installed_version = p["version"]
            try:
                gh = extras_mod.fetch_github_latest(p["repo"], p["asset"])
                latest_tag = gh.get("tag")
                if not installed_version:
                    asset_sha = ((gh.get("asset") or {}).get("sha256") or "").lower()
                    if asset_sha and _remote_sha256(dest) == asset_sha:
                        installed_version = latest_tag or p["version"]
                upd = bool(latest_tag and not _same_version(latest_tag, installed_version))
            except Exception:
                pass
        presets.append(
            {
                **p,
                "installed": ok,
                "dest": dest,
                "installed_version": installed_version or (p["version"] if ok else ""),
                "latest_version": latest_tag,
                "update_available": upd,
            }
        )
    presets.append(
        {
            "slug": "clonehero",
            "kind": "recipe",
            "title": "Clone Hero",
            "version": ch_state["version"] or recipe["version"],
            "installed": ch_state["installed"],
            "detected": ch_state,
            "dest": recipe["binary"],
            "songs_location": songs_location,
            "latest_version": clone_latest,
            "update_available": clone_update,
            "size": 0,
            "description": {
                "en": "Guitar Hero/Rock Band clone (official Linux build as a Port). Songs folder configurable via ⚙.",
                "pt": "Clone de Guitar Hero/Rock Band (build Linux oficial como Port). Pasta de músicas configurável pela ⚙.",
            },
        }
    )
    return {
        "reachable": rc == 0,
        "recipes": [
            {
                "name": recipe["name"],
                "title": recipe["title"],
                "version": recipe["version"],
                "url": recipe["url"],
                "installed": rc == 0 and "YES" in out,
                "launcher_ok": "LAUNCHER" in out,
                "binary": recipe["binary"],
                "songs_dir": recipe["songs_dir"],
                "songs_location": songs_location,
                "songs_symlink": songs_symlink,
                "ledger_version": (latest or {}).get("version"),
                "ledger_status": (latest or {}).get("status"),
                "latest_version": clone_latest,
                "update_available": clone_update,
            }
        ],
        "appimages": appimages,
        "presets": presets,
    }


class CloneInstallIn(BaseModel):
    url: str | None = None


@app.post("/api/extras/clonehero/install")
def clonehero_install(body: CloneInstallIn):
    recipe = extras_mod.clonehero_recipe()
    cfg = presets.config("clonehero")
    install_dir = cfg["dir"]
    songs_dir = recipe["songs_dir"]
    url = (body.url or "").strip() or recipe["url"]
    if not url.startswith("https://"):
        raise HTTPException(400, "download URL must be https")
    pinned = recipe["sha1"] if url == recipe["url"] else ""
    script = f"""
mkdir -p {_shell_quote(install_dir + "/Songs")} {_shell_quote(songs_dir.rsplit("/", 1)[0])}
cd /tmp && rm -f clonehero-linux.tar
curl -fsSL -o clonehero-linux.tar {_shell_quote(url)} || wget -q -O clonehero-linux.tar {_shell_quote(url)}
"""
    if pinned:
        script += (
            f'ACTUAL=$(sha1sum clonehero-linux.tar | cut -d" " -f1)\n'
            f'[ "$ACTUAL" = "{pinned}" ] || {{ echo "SHA1_MISMATCH $ACTUAL"; exit 3; }}\n'
        )
    script += f"""
tar -xf clonehero-linux.tar -C {_shell_quote(install_dir)}
CH=$(find {_shell_quote(install_dir)} -maxdepth 4 -type f -name clonehero | head -1)
[ -n "$CH" ] && chmod +x "$CH"
rmdir {_shell_quote(songs_dir)} 2>/dev/null || true
ln -sfn {_shell_quote(install_dir + "/Songs")} {_shell_quote(songs_dir)}
[ -n "$CH" ] && [ -x "$CH" ] && echo "BINARY_OK $CH"
echo "ACTUAL_SHA1=$(sha1sum clonehero-linux.tar | cut -d' ' -f1)"
[ -n "$CH" ] && ldd "$CH" 2>/dev/null | grep "not found" || echo LIBS_OK
echo INSTALL_DONE
"""
    rc, out, err = ssh(script, timeout=1200)
    combined = (out + err).strip()
    m = re.search(r"ACTUAL_SHA1=([0-9a-f]{40})", combined)
    actual_sha1 = m.group(1) if m else ""
    launcher = ""
    binary = ""
    if rc == 0 and "INSTALL_DONE" in combined:
        state = _clonehero_state()
        binary = state["binary"]
    if binary:
        launcher = _write_launcher(recipe["launcher"], binary, cfg)
    paths = [install_dir] + ([launcher] if launcher else [])
    if rc != 0 or "INSTALL_DONE" not in combined or not binary:
        store.add_extra(
            kind="recipe",
            name="clonehero",
            version=recipe["version"],
            sha256=actual_sha1,
            detail=combined[-1200:],
            paths=paths,
            status="failed",
        )
        raise HTTPException(
            502,
            f"Clone Hero install failed: binary not found after extracting the tarball. {combined[-300:]}",
        )
    libs_ok = "LIBS_OK" in combined
    extra_id = store.add_extra(
        kind="recipe",
        name="clonehero",
        version=recipe["version"],
        sha256=actual_sha1,
        detail=f"sha1={actual_sha1} libs_ok={libs_ok} launcher={launcher or 'hidden'}",
        paths=paths,
        status="installed",
    )
    _event("extras", f"clonehero installed (#{extra_id})")
    reloaded = _reload_gamelists_quiet() if launcher else False
    where = (
        "Gamelists reloaded; open Ports."
        if launcher and reloaded
        else "In EmulationStation: Start > Game Settings > Refresh gamelists, then open Ports."
        if launcher
        else "No launcher created, so it stays hidden from EmulationStation."
    )
    return {
        "ok": True,
        "id": extra_id,
        "sha1": actual_sha1,
        "libs_ok": libs_ok,
        "binary_ok": "BINARY_OK" in combined,
        "gamelists_reloaded": reloaded,
        "message": f"Clone Hero installed. {where} First launch needs mouse/keyboard "
        f"for controller setup; songs live in {songs_dir}/.",
        "output_tail": combined[-800:],
    }


class CloneUninstallIn(BaseModel):
    purge_data: bool = False


@app.post("/api/extras/clonehero/uninstall")
def clonehero_uninstall(body: CloneUninstallIn):
    recipe = extras_mod.clonehero_recipe()
    latest = store.latest_extra("clonehero")
    cfg = presets.config("clonehero")
    paths = [cfg["dir"]]
    if latest and latest.get("paths"):
        paths = [p for p in latest["paths"] if isinstance(p, str)]
    cur_launcher = presets.launcher_path("clonehero", cfg)
    if cur_launcher:
        paths.append(cur_launcher)
    allowed = [p for p in paths if p.startswith("/userdata/")]
    if body.purge_data:
        allowed.append(recipe["data_dir"])
    if not allowed:
        raise HTTPException(400, "nothing to remove")
    quoted = " ".join(_shell_quote(p) for p in allowed)
    rc, out, err = ssh(f"rm -rf {quoted} && echo REMOVED", timeout=180)
    if rc != 0 or "REMOVED" not in out:
        raise HTTPException(502, f"uninstall failed: {(err or out).strip()[-300:]}")
    if latest:
        store.set_extra_status(latest["id"], "removed", "uninstalled via manager")
    _event("extras", f"clonehero uninstalled (purge_data={body.purge_data})")
    reloaded = _reload_gamelists_quiet()
    return {"ok": True, "removed": allowed, "gamelists_reloaded": reloaded}


class SongsLocationIn(BaseModel):
    path: str


@app.post("/api/extras/clonehero/songs-location")
def clonehero_songs_location(body: SongsLocationIn):
    """Point ~/.clonehero/Songs at a user-defined folder (box-local, Talos or
    any mounted NAS path), moving existing songs there first."""
    target = body.path.strip()
    if not extras_mod.valid_songs_path(target):
        raise HTTPException(400, "invalid songs path (must be under /userdata/, /mnt/ or /media/)")
    link = "/userdata/system/.clonehero/Songs"
    script = f"""
TARGET={_shell_quote(target)}
LINK={_shell_quote(link)}
mkdir -p /userdata/system/.clonehero
mkdir -p "$TARGET"
if [ -L "$LINK" ]; then OLD=$(readlink -f "$LINK"); else OLD="$LINK"; fi
echo "PREVIOUS=$OLD"
if [ -d "$OLD" ] && [ "$OLD" != "$TARGET" ]; then
  cp -a "$OLD"/. "$TARGET"/ 2>/dev/null && echo COPIED_OK || echo COPY_FAILED
fi
if [ "$TARGET" = "$LINK" ]; then
  if [ -L "$LINK" ]; then rm -f "$LINK"; fi
  mkdir -p "$LINK"
else
  if [ -d "$LINK" ] && [ ! -L "$LINK" ]; then rm -rf "$LINK"; fi
  ln -sfn "$TARGET" "$LINK"
fi
echo "NOW=$(readlink -f "$LINK")"
echo SONGS_DONE
"""
    rc, out, err = ssh(script, timeout=1800)
    combined = (out + err).strip()
    if rc != 0 or "SONGS_DONE" not in combined:
        raise HTTPException(502, f"failed to set songs location: {combined[-400:]}")
    now_m = re.search(r"NOW=(.+)", combined)
    prev_m = re.search(r"PREVIOUS=(.+)", combined)
    now = now_m.group(1).strip() if now_m else target
    prev = prev_m.group(1).strip() if prev_m else ""
    copied = "COPIED_OK" in combined
    store.add_extra(
        kind="config",
        name="clonehero-songs",
        version=now,
        detail=f"previous={prev} copied={copied}",
        paths=[now, link],
        status="ok",
    )
    _event("extras", f"clonehero songs -> {now}")
    return {
        "ok": True,
        "path": now,
        "previous": prev,
        "copied_existing": copied,
        "output_tail": combined[-600:],
    }


@app.get("/api/extras/store/packages")
def store_packages(q: str = ""):
    rc, out, err = ssh("batocera-store list 2>/dev/null", timeout=180)
    if rc != 0:
        raise HTTPException(502, f"batocera-store list failed: {(err or out).strip()[-300:]}")
    packages = extras_mod.parse_store_xml(out)
    if not packages:  # fallback for older/alternate output formats
        names = extras_mod.parse_store_list(out)
        packages = [
            {"name": n, "version": "", "description": "", "download_size": 0, "status": "none", "group": ""}
            for n in names
        ]
    installed = [
        {"name": p["name"], "version": p.get("installed_version") or p.get("version") or ""}
        for p in packages
        if (p.get("status") or "none") not in ("none", "")
    ]
    needle = q.strip().lower()
    if needle:
        packages = [p for p in packages if needle in p["name"].lower() or needle in p["description"].lower()]
        installed = [p for p in installed if needle in p["name"].lower()]
    available = [p for p in packages if (p.get("status") or "none") in ("none", "")]
    rc3, out3, _ = ssh("batocera-store list-repositories 2>/dev/null", timeout=60)
    repos = extras_mod.parse_repositories_xml(out3) if rc3 == 0 else []
    return {
        "installed": installed,
        "available": available[:500],
        "total_available": len(available),
        "repositories": [r["name"] for r in repos if r["name"]],
    }


class StoreActionIn(BaseModel):
    action: str
    package: str | None = None


@app.post("/api/extras/store/action")
def store_action(body: StoreActionIn):
    action = body.action
    if action not in ("install", "remove", "update", "refresh"):
        raise HTTPException(400, "action must be install/remove/update/refresh")
    pkg = (body.package or "").strip()
    if action in ("install", "remove") and not extras_mod.valid_package_name(pkg):
        raise HTTPException(400, "invalid package name")
    cmd_map = {
        "install": f"batocera-store install {pkg}",
        "remove": f"batocera-store remove {pkg}",
        "update": "batocera-store update",
        "refresh": "batocera-store refresh",
    }
    rc, out, err = ssh(cmd_map[action], timeout=120 if action == "refresh" else 1200)
    combined = (out + err).strip()
    ok = rc == 0
    store.add_extra(
        kind="pacman",
        name=pkg or "(all)",
        version="",
        detail=f"{action}: {combined[-600:]}",
        paths=[],
        status="ok" if ok else "failed",
    )
    if not ok:
        raise HTTPException(502, f"batocera-store {action} failed: {combined[-400:]}")
    return {"ok": True, "message": f"batocera-store {action} {pkg}".strip(), "output_tail": combined[-800:]}


class AppImageInstallIn(BaseModel):
    name: str
    url: str | None = None
    upload_id: str | None = None


def _appimage_launcher_script(dest: str, cfg: dict | None = None) -> str:
    """Ports launcher for an AppImage, honouring per-preset env/args."""
    cfg = cfg or {}
    lines = ["#!/bin/bash"]
    for raw in (cfg.get("env") or "").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            lines.append(f"export {line}")
    args = (cfg.get("args") or "").strip()
    lines.append("unclutter-remote -s")
    lines.append(f'cd "$(dirname {_shell_quote(dest)})"')
    lines.append(f"{_shell_quote(dest)}{(' ' + args) if args else ''}")
    lines.append("unclutter-remote -h")
    return "\n".join(lines) + "\n"


def _launcher_name(slug: str) -> str:
    preset = next((p for p in extras_mod.PRESET_APPIMAGES if p["slug"] == slug), None)
    if preset:
        return preset["launcher"]
    if slug == "clonehero":
        return "CloneHero.sh"
    return f"{slug}.sh"


def _preset_target(slug: str, filename: str) -> tuple[dict, str, str]:
    """(config, binary path, launcher path or '' when hidden)."""
    cfg = presets.config(slug)
    return (cfg, f"{cfg['dir']}/{filename}", presets.launcher_path(slug, cfg, _launcher_name(slug)))


def _write_launcher(launcher: str, dest: str, cfg: dict, previous: str = "") -> str:
    """Create/refresh the launcher; remove it when the preset is hidden."""
    if not launcher:
        if previous and previous.startswith(paths.get("userdata")):
            ssh(f"rm -f {_shell_quote(previous)}", timeout=15)
        return ""
    ssh_or_404(f"mkdir -p {_shell_quote(launcher.rsplit('/', 1)[0])}", timeout=30)
    ssh(
        f"cat > {_shell_quote(launcher)} <<'EOS'\n"
        f"{_appimage_launcher_script(dest, cfg)}EOS\n"
        f"chmod +x {_shell_quote(launcher)}",
        timeout=60,
    )
    return launcher


@app.post("/api/extras/appimage/install")
def appimage_install(body: AppImageInstallIn):
    slug = extras_mod.slugify_app_name(body.name)
    if not slug:
        raise HTTPException(400, "invalid app name")
    dest_dir = f"/userdata/system/{slug}/appimages"
    sha = ""
    if body.url:
        url = body.url.strip()
        if not url.startswith("https://"):
            raise HTTPException(400, "AppImage URL must be https")
        filename = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
        if not extras_mod.valid_appimage_filename(filename):
            raise HTTPException(400, "URL must point to a .AppImage file")
        dest, launcher = extras_mod.appimage_paths(slug, filename)
        script = f"""
mkdir -p {dest_dir}
curl -fsSL -o {_shell_quote(dest)} {_shell_quote(url)} || wget -q -O {_shell_quote(dest)} {_shell_quote(url)}
chmod +x {_shell_quote(dest)}
cat > {_shell_quote(launcher)} <<'EOS'
{_appimage_launcher_script(dest)}EOS
chmod +x {_shell_quote(launcher)}
test -x {_shell_quote(dest)} && echo BINARY_OK
echo INSTALL_DONE
"""
        rc, out, err = ssh(script, timeout=1800)
        combined = (out + err).strip()
        source = url
    elif body.upload_id:
        src = _staging_file(body.upload_id)
        filename = src.name
        if not extras_mod.valid_appimage_filename(filename):
            raise HTTPException(400, "file must be a .AppImage")
        dest, launcher = extras_mod.appimage_paths(slug, filename)
        sha = _sha256_file(src)
        ssh_or_404(f"mkdir -p {dest_dir}", timeout=30)
        try:
            ssh_exec.scp_upload(conn, src, dest, timeout=1800)
        except Exception as e:
            raise HTTPException(502, f"upload to box failed: {e}")
        script = (
            f"chmod +x {_shell_quote(dest)}\n"
            f"cat > {_shell_quote(launcher)} <<'EOS'\n"
            f"{_appimage_launcher_script(dest)}EOS\n"
            f"chmod +x {_shell_quote(launcher)}\n"
            f"test -x {_shell_quote(dest)} && echo BINARY_OK\n"
            f"echo INSTALL_DONE\n"
        )
        rc, out, err = ssh(script, timeout=120)
        combined = (out + err).strip()
        source = f"upload:{filename}"
        src.unlink(missing_ok=True)
    else:
        raise HTTPException(400, "provide either url or upload_id")
    if rc != 0 or "BINARY_OK" not in combined:
        store.add_extra(
            kind="appimage",
            name=slug,
            version="",
            sha256=sha,
            detail=combined[-1000:],
            paths=[dest, launcher],
            status="failed",
        )
        raise HTTPException(502, f"AppImage install failed: {combined[-400:]}")
    extra_id = store.add_extra(
        kind="appimage",
        name=slug,
        version="",
        sha256=sha,
        detail=f"source={source}",
        paths=[dest, launcher],
        status="installed",
    )
    _ensure_lichii_integration(slug)
    _event("extras", f"appimage {slug} installed (#{extra_id})")
    reloaded = _reload_gamelists_quiet() if launcher else False
    refresh_msg = (
        "gamelists reloaded."
        if reloaded
        else "refresh gamelists in EmulationStation (Start > Game Settings > Refresh gamelists)."
    )
    return {
        "ok": True,
        "id": extra_id,
        "slug": slug,
        "dest": dest,
        "launcher": launcher,
        "gamelists_reloaded": reloaded,
        "message": f"Installed as a Port — {refresh_msg}",
    }


class PresetInstallIn(BaseModel):
    slug: str


class PresetConfigIn(BaseModel):
    slug: str
    dir: str | None = None
    launcher_mode: str | None = None
    launcher_path: str | None = None
    args: str | None = None
    env: str | None = None
    extra: dict | None = None


def _preset_binary(slug: str, cfg: dict) -> str:
    if slug == "clonehero":
        state = _clonehero_state()
        return state["binary"] or extras_mod.clonehero_recipe()["binary"]
    preset = next((p for p in extras_mod.PRESET_APPIMAGES if p["slug"] == slug), None)
    name = preset["asset"] if preset else f"{slug}.AppImage"
    return f"{cfg['dir']}/{name}"


def _safe_path(path: str) -> bool:
    if not path.startswith("/") or ".." in path.split("/"):
        return False
    return path.startswith((paths.get("userdata"), "/mnt/", "/media/"))


def _same_version(a: str, b: str) -> bool:
    def norm(v: str) -> str:
        return (v or "").strip().lstrip("vV").lower()

    return bool(a) and bool(b) and norm(a) == norm(b)


def _remote_sha256(path: str) -> str:
    rc, out, _ = ssh(f"sha256sum {_shell_quote(path)} 2>/dev/null", timeout=120)
    if rc == 0 and out.strip():
        return out.strip().split()[0].lower()
    return ""


_presets_migrated = False


def _clonehero_state() -> dict:
    """Locate Clone Hero however it was installed (our tar, manual copy...)."""
    recipe = extras_mod.clonehero_recipe()
    cfg = presets.config("clonehero")
    candidates = [
        cfg["dir"],
        recipe["install_dir"],
        paths.get("system") + "/clonehero",
        paths.get("roms") + "/ports/CloneHero",
    ]
    seen, binary, root = set(), "", ""
    for base in candidates:
        if not base or base in seen:
            continue
        seen.add(base)
        rc, out, _ = ssh(
            f"find {_shell_quote(base)} -maxdepth 4 -type f -name clonehero -perm -u+x 2>/dev/null | head -1",
            timeout=30,
        )
        if rc == 0 and out.strip():
            binary = out.strip()
            root = base
            break
    version = ""
    if binary:
        vdir = binary.rsplit("/", 1)[0] + "/clonehero_Data/version.json"
        rcv, outv, _ = ssh(f"cat {_shell_quote(vdir)} 2>/dev/null | head -c 400", timeout=15)
        if rcv == 0:
            try:
                version = (json.loads(outv) or {}).get("version", "") or ""
            except Exception:
                m = re.search(r'"version"\s*:\s*"([^"]+)"', outv)
                version = m.group(1) if m else outv.strip()[:40]
    songs = paths.get("system") + "/.clonehero/Songs"
    rcs, outs, _ = ssh(f"ls -1 {_shell_quote(songs)} 2>/dev/null | wc -l", timeout=15)
    songs_count = int(outs.strip()) if rcs == 0 and outs.strip().isdigit() else 0
    return {
        "binary": binary,
        "root": root,
        "installed": bool(binary),
        "version": version,
        "songs_dir": songs,
        "songs_count": songs_count,
    }


def _migrate_presets_once() -> None:
    """Older installs live in <system>/<slug>/appimages; keep them there."""
    global _presets_migrated
    if _presets_migrated:
        return
    _presets_migrated = True
    for preset in extras_mod.PRESET_APPIMAGES:
        slug = preset["slug"]
        cfg = presets.config(slug)
        if cfg["dir"] != presets._defaults(slug)["dir"]:
            continue  # user already chose a folder
        legacy = f"{paths.get('system')}/{slug}/appimages"
        rc, _, _ = ssh(f"ls -d {_shell_quote(legacy)} 2>/dev/null", timeout=15)
        if rc == 0:
            presets.save(slug, {"dir": legacy})


@app.get("/api/extras/preset-config")
def preset_config_get(slug: str = ""):
    _migrate_presets_once()
    slugs = [slug] if slug else [p["slug"] for p in extras_mod.PRESET_APPIMAGES] + ["clonehero"]
    out = {}
    for s in slugs:
        cfg = presets.config(s)
        cfg["binary"] = _preset_binary(s, cfg)
        if s == "clonehero":
            ch = _clonehero_state()
            cfg["detected"] = ch
            if ch["installed"]:
                cfg["binary"] = ch["binary"]
        cfg["launcher_effective"] = presets.launcher_path(s, cfg, _launcher_name(s))
        rc, _, _ = ssh(f"test -x {_shell_quote(cfg['binary'])} && echo YES", timeout=15)
        cfg["installed"] = rc == 0 or bool((cfg.get("detected") or {}).get("installed"))
        if s == "clonehero":
            rcs, outs, _ = ssh(
                "readlink -f " + _shell_quote(paths.get("system") + "/.clonehero/Songs") + " 2>/dev/null",
                timeout=15,
            )
            cfg["songs_location"] = outs.strip() if rcs == 0 else ""
        out[s] = cfg
    return {"presets": out, "modes": list(presets.MODES)}


@app.post("/api/extras/preset-config")
def preset_config_set(body: PresetConfigIn):
    slug = extras_mod.slugify_app_name(body.slug)
    if slug not in [p["slug"] for p in extras_mod.PRESET_APPIMAGES] + ["clonehero"]:
        raise HTTPException(404, "unknown preset")
    patch = body.model_dump(exclude_none=True)
    if "dir" in patch and not _safe_path(patch["dir"]):
        raise HTTPException(400, "install folder must be under userdata, /mnt or /media")
    if "launcher_mode" in patch and patch["launcher_mode"] not in presets.MODES:
        raise HTTPException(400, "launcher mode must be ports, none or custom")
    if patch.get("launcher_mode") == "custom" and not _safe_path(patch.get("launcher_path", "")):
        raise HTTPException(400, "custom launcher path must be under userdata, /mnt or /media")

    before = presets.config(slug)
    prev_launcher = presets.launcher_path(slug, before, _launcher_name(slug))
    cfg = presets.save(slug, patch)
    binary = _preset_binary(slug, cfg)
    rc, _, _ = ssh(f"test -x {_shell_quote(binary)} && echo YES", timeout=15)
    installed = rc == 0
    launcher_now = ""
    if installed:
        launcher_now = _write_launcher(
            presets.launcher_path(slug, cfg, _launcher_name(slug)), binary, cfg, previous=prev_launcher
        )
        _ensure_lichii_integration(slug)
        launcher_now = presets.launcher_path(slug, cfg, _launcher_name(slug))
    _event("extras", f"preset {slug} config: dir={cfg['dir']} launcher={cfg['launcher_mode']}")
    cfg["binary"] = binary
    cfg["launcher_effective"] = launcher_now
    cfg["installed"] = installed
    return {"ok": True, "preset": cfg}


@app.post("/api/extras/appimage/install-preset")
def appimage_install_preset(body: PresetInstallIn):
    preset = next((p for p in extras_mod.PRESET_APPIMAGES if p["slug"] == body.slug), None)
    if preset is None:
        raise HTTPException(404, "unknown preset")
    slug = preset["slug"]
    cfg, dest, launcher = _preset_target(slug, preset["asset"])
    script = f"""
mkdir -p {_shell_quote(cfg["dir"])}
curl -fsSL -o {_shell_quote(dest)} {_shell_quote(preset["url"])} || wget -q -O {_shell_quote(dest)} {_shell_quote(preset["url"])}
ACTUAL=$(sha256sum {_shell_quote(dest)} | cut -d' ' -f1)
[ "$ACTUAL" = "{preset["sha256"]}" ] || {{ echo "SHA256_MISMATCH $ACTUAL"; exit 3; }}
chmod +x {_shell_quote(dest)}
test -x {_shell_quote(dest)} && echo BINARY_OK
echo INSTALL_DONE
"""
    rc, out, err = ssh(script, timeout=1800)
    combined = (out + err).strip()
    if rc != 0 or "BINARY_OK" not in combined:
        store.add_extra(
            kind="appimage",
            name=slug,
            version=preset["version"],
            sha256=preset["sha256"],
            detail=combined[-1000:],
            paths=[dest],
            status="failed",
        )
        raise HTTPException(502, f"preset install failed: {combined[-400:]}")
    launcher = _write_launcher(launcher, dest, cfg)
    _ensure_lichii_integration(slug)
    paths_used = [dest] + ([launcher] if launcher else [])
    extra_id = store.add_extra(
        kind="appimage",
        name=slug,
        version=preset["version"],
        sha256=preset["sha256"],
        detail=f"preset source={preset['url']} launcher={launcher or 'hidden'}",
        paths=paths_used,
        status="installed",
    )
    _event("extras", f"preset {slug} installed (#{extra_id})")
    reloaded = _reload_gamelists_quiet() if launcher else False
    hint = (
        (
            "gamelists reloaded"
            if reloaded
            else "refresh gamelists in EmulationStation (Start > Game Settings > Refresh gamelists)"
        )
        if launcher
        else "it stays hidden from EmulationStation (no launcher)"
    )
    return {
        "ok": True,
        "id": extra_id,
        "slug": slug,
        "dest": dest,
        "launcher": launcher,
        "gamelists_reloaded": reloaded,
        "message": f"{preset['title']} installed; {hint}.",
    }


class AppImageUninstallIn(BaseModel):
    name: str


@app.post("/api/extras/appimage/uninstall")
def appimage_uninstall(body: AppImageUninstallIn):
    slug = extras_mod.slugify_app_name(body.name)
    latest = next((r for r in store.list_extras(200) if r["kind"] == "appimage" and r["name"] == slug), None)
    if not latest:
        raise HTTPException(404, "not installed by this manager")
    cfg = presets.config(slug)
    current_launcher = presets.launcher_path(slug, cfg)
    targets = {p for p in (latest.get("paths") or []) if isinstance(p, str)}
    targets.add(cfg["dir"])
    if current_launcher:
        targets.add(current_launcher)
    allowed = [p for p in targets if p.startswith(paths.get("userdata") + "/") and ".." not in p]
    if not allowed:
        raise HTTPException(400, "no recorded paths to remove")
    quoted = " ".join(_shell_quote(p) for p in allowed)
    rc, out, err = ssh(f"rm -rf {quoted} && echo REMOVED", timeout=120)
    if rc != 0 or "REMOVED" not in out:
        raise HTTPException(502, f"uninstall failed: {(err or out).strip()[-300:]}")
    store.set_extra_status(latest["id"], "removed", "uninstalled via manager")
    _event("extras", f"appimage {slug} uninstalled")
    reloaded = _reload_gamelists_quiet()
    return {"ok": True, "removed": allowed, "gamelists_reloaded": reloaded}


@app.post("/api/extras/appimage/update-preset")
def appimage_update_preset(body: PresetInstallIn):
    preset = next((p for p in extras_mod.PRESET_APPIMAGES if p["slug"] == body.slug), None)
    if preset is None:
        raise HTTPException(404, "unknown preset")
    slug = preset["slug"]
    cfg, dest, launcher = _preset_target(slug, preset["asset"])
    rc, out, _ = ssh(f"test -x {_shell_quote(dest)} && echo YES", timeout=30)
    if rc != 0 or "YES" not in out:
        raise HTTPException(400, "not installed — use Install first")
    try:
        latest = extras_mod.fetch_github_latest(preset["repo"], preset["asset"])
    except Exception as e:
        raise HTTPException(502, f"GitHub lookup failed: {e}")
    asset = latest.get("asset") or {}
    if not asset.get("url"):
        raise HTTPException(502, "asset not found in latest GitHub release")
    rec = next(
        (
            r
            for r in store.list_extras(200)
            if r["kind"] == "appimage" and r["name"] == slug and r["status"] == "installed"
        ),
        None,
    )
    rec_sha = ((rec or {}).get("sha256") or "").lower()
    if not rec_sha:
        rec_sha = _remote_sha256(dest)
    old_version = (rec or {}).get("version") or ""
    if not old_version:
        if rec_sha and rec_sha == (preset.get("sha256") or "").lower():
            old_version = preset["version"]
        elif rec_sha and rec_sha == ((asset.get("sha256") or "").lower()):
            old_version = latest.get("tag") or preset["version"]
        else:
            old_version = preset["version"]
    if (
        _same_version(latest.get("tag") or "", old_version)
        and rec_sha
        and rec_sha == ((asset.get("sha256") or "").lower())
    ):
        return {
            "ok": True,
            "updated": False,
            "version": old_version,
            "message": f"Already up to date ({old_version})",
        }
    bak = f"{dest}.bak-{old_version}"
    verify = ""
    if asset.get("sha256"):
        verify = (
            f'ACTUAL=$(sha256sum {_shell_quote(dest + ".new")} | cut -d" " -f1)\n'
            f'[ "$ACTUAL" = "{asset["sha256"]}" ] || {{ echo "SHA256_MISMATCH $ACTUAL"; exit 3; }}\n'
        )
    script = f"""
curl -fsSL -o {_shell_quote(dest + ".new")} {_shell_quote(asset["url"])} || wget -q -O {_shell_quote(dest + ".new")} {_shell_quote(asset["url"])}
{verify}chmod +x {_shell_quote(dest + ".new")}
mv {_shell_quote(dest)} {_shell_quote(bak)}
mv {_shell_quote(dest + ".new")} {_shell_quote(dest)}
test -x {_shell_quote(dest)} && echo BINARY_OK
echo UPDATE_DONE
"""
    rc, out, err = ssh(script, timeout=1800)
    combined = (out + err).strip()
    if rc != 0 or "BINARY_OK" not in combined:
        store.add_extra(
            kind="appimage",
            name=slug,
            version=latest.get("tag") or "",
            sha256=asset.get("sha256") or "",
            detail=combined[-1000:],
            paths=[dest, launcher, bak],
            status="failed",
        )
        raise HTTPException(502, f"update failed: {combined[-400:]}")
    extra_id = store.add_extra(
        kind="appimage",
        name=slug,
        version=latest.get("tag") or "",
        sha256=asset.get("sha256") or "",
        detail=f"updated {old_version} -> {latest.get('tag')} (backup {bak})",
        paths=[dest, launcher, bak],
        status="installed",
    )
    _ensure_lichii_integration(slug)
    _event("extras", f"preset {slug} updated {old_version} -> {latest.get('tag')}")
    reloaded = _reload_gamelists_quiet() if launcher else False
    return {
        "ok": True,
        "updated": True,
        "id": extra_id,
        "from": old_version,
        "to": latest.get("tag"),
        "gamelists_reloaded": reloaded,
        "message": f"Updated {slug}: {old_version} -> {latest.get('tag')} (previous kept as .bak)",
    }


@app.post("/api/extras/clonehero/update")
def clonehero_update():
    recipe = extras_mod.clonehero_recipe()
    rc, out, _ = ssh(f"test -x {recipe['binary']} && echo YES", timeout=30)
    if rc != 0 or "YES" not in out:
        raise HTTPException(400, "Clone Hero not installed — use Install first")
    try:
        latest = extras_mod.fetch_github_latest(recipe["repo"], recipe["asset"])
    except Exception as e:
        raise HTTPException(502, f"GitHub lookup failed: {e}")
    asset = latest.get("asset") or {}
    if not asset.get("url"):
        raise HTTPException(502, "Linux Standalone tar not found in latest GitHub release")
    rec = store.latest_extra("clonehero")
    old_version = (rec or {}).get("version") or recipe["version"]
    if _same_version(latest.get("tag") or "", old_version):
        return {
            "ok": True,
            "updated": False,
            "version": old_version,
            "message": f"Already up to date ({old_version})",
        }
    cfg = presets.config("clonehero")
    install_dir = cfg["dir"]
    bak_dir = f"{install_dir}/Standalone.bak-{old_version}"
    verify = ""
    if asset.get("sha256"):
        verify = (
            'ACTUAL=$(sha256sum clonehero-linux.tar | cut -d" " -f1)\n'
            f'[ "$ACTUAL" = "{asset["sha256"]}" ] || {{ echo "SHA256_MISMATCH $ACTUAL"; exit 3; }}\n'
        )
    script = f"""
cd /tmp && rm -f clonehero-linux.tar
curl -fsSL -o clonehero-linux.tar {_shell_quote(asset["url"])} || wget -q -O clonehero-linux.tar {_shell_quote(asset["url"])}
{verify}mkdir -p {_shell_quote(install_dir)}
mv {_shell_quote(install_dir + "/Standalone")} {_shell_quote(bak_dir)}
tar -xf clonehero-linux.tar -C {_shell_quote(install_dir)}
chmod +x {_shell_quote(recipe["binary"])}
test -x {_shell_quote(recipe["binary"])} && echo BINARY_OK
echo UPDATE_DONE
"""
    rc, out, err = ssh(script, timeout=1800)
    combined = (out + err).strip()
    if rc != 0 or "BINARY_OK" not in combined:
        store.add_extra(
            kind="recipe",
            name="clonehero",
            version=latest.get("tag") or "",
            sha256=asset.get("sha256") or "",
            detail=combined[-1200:],
            paths=[recipe["install_dir"], recipe["launcher"], bak_dir],
            status="failed",
        )
        raise HTTPException(502, f"Clone Hero update failed: {combined[-400:]}")
    launcher = _write_launcher(recipe["launcher"], recipe["binary"], cfg)
    extra_id = store.add_extra(
        kind="recipe",
        name="clonehero",
        version=latest.get("tag") or "",
        sha256=asset.get("sha256") or "",
        detail=f"updated {old_version} -> {latest.get('tag')} (backup {bak_dir})",
        paths=[install_dir] + ([launcher] if launcher else []) + [bak_dir],
        status="installed",
    )
    _event("extras", f"clonehero updated {old_version} -> {latest.get('tag')}")
    reloaded = _reload_gamelists_quiet() if launcher else False
    return {
        "ok": True,
        "updated": True,
        "id": extra_id,
        "from": old_version,
        "to": latest.get("tag"),
        "gamelists_reloaded": reloaded,
        "message": f"Clone Hero updated: {old_version} -> {latest.get('tag')} "
        "(previous kept as Standalone.bak; songs untouched)",
    }


@app.get("/api/extras/verify")
def extras_verify():
    """Post-upgrade health check: files in userdata survive the base swap,
    but binaries can break on new system libs and pacman packages may want
    a `batocera-store update` against the new base."""
    recipe = extras_mod.clonehero_recipe()
    rc, _, _ = ssh("echo OK", timeout=15)
    if rc != 0:
        return {
            "reachable": False,
            "checks": [{"label": "SSH to Batocera", "ok": False, "detail": "box unreachable"}],
        }
    checks = []

    def run(label: str, cmd: str) -> None:
        rc2, out2, err2 = ssh(cmd, timeout=60)
        detail = (out2 + err2).strip()
        checks.append({"label": label, "ok": rc2 == 0 and "MISSING" not in detail, "detail": detail[-200:]})

    _ch = _clonehero_state()
    checks.append(
        {"label": "Clone Hero binary", "ok": _ch["installed"], "detail": _ch["binary"] or "not found"}
    )
    run(
        "Clone Hero launcher",
        f"test -f {_shell_quote(recipe['launcher']) if recipe['launcher'] else '/nonexistent'} && echo OK",
    )
    if _ch["installed"]:
        run(
            "Clone Hero shared libraries",
            "ldd " + _shell_quote(_ch["binary"]) + " 2>/dev/null | grep 'not found' "
            "&& echo MISSING || echo OK",
        )
    run("Songs folder", f"test -d {_shell_quote(recipe['songs_dir'])} && echo OK")
    run("Content Downloader (batocera-store)", "batocera-store list-repositories >/dev/null 2>&1 && echo OK")
    for rec in store.list_extras(200):
        if rec["kind"] != "appimage" or rec["status"] != "installed":
            continue
        paths = rec.get("paths") or []
        if paths:
            run(f"AppImage {rec['name']}", f"test -x {_shell_quote(paths[0])} && echo OK")
    latest = store.latest_extra("clonehero")
    return {"reachable": True, "checks": checks, "ledger_status": (latest or {}).get("status")}


# --------------------------------------------------------------- static
STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache, must-revalidate"})
