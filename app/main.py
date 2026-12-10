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
import shutil
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import conf as conf_mod
import parsers
import ssh_exec
from ssh_exec import Connection
from store import Store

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


# --------------------------------------------------------------- settings
def load_settings() -> None:
    if SETTINGS_FILE.exists():
        try:
            d = json.loads(SETTINGS_FILE.read_text())
            conn.host = d.get("host", conn.host)
            conn.user = d.get("user", conn.user)
            conn.port = int(d.get("port", conn.port))
            conn.auth = d.get("auth", conn.auth)
            conn.password = d.get("password", "")
        except Exception:
            pass


def save_settings() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps({
        "host": conn.host, "user": conn.user, "port": conn.port,
        "auth": conn.auth, "password": conn.password,
    }))
    SETTINGS_FILE.chmod(0o600)


load_settings()


@app.middleware("http")
async def token_guard(request: Request, call_next):
    if TOKEN and request.url.path.startswith("/api/") and request.url.path != "/api/health":
        supplied = request.headers.get("x-control-token", "")
        if supplied != TOKEN:
            return JSONResponse({"error": "token inválido ou ausente"}, status_code=401)
    return await call_next(request)


def ssh(cmd: str, timeout: int = 120, password: bool = False) -> tuple[int, str, str]:
    use_pw = password or conn.auth == "password"
    try:
        return ssh_exec.run(conn, cmd, timeout=timeout, password=use_pw)
    except Exception as exc:  # timeouts, DNS, etc.
        return 1, "", str(exc)


def ssh_or_404(cmd: str, timeout: int = 120) -> str:
    rc, out, err = ssh(cmd, timeout=timeout)
    if rc != 0:
        raise HTTPException(502, f"SSH falhou: {(err or out).strip()[-400:]}")
    return out


# --------------------------------------------------------------- connection
@app.get("/api/health")
def health():
    return {"ok": True, "service": "batocera-control"}


@app.get("/api/connection")
def get_connection():
    _, pub = ssh_exec.ensure_keypair()
    return {
        "host": conn.host, "user": conn.user, "port": conn.port, "auth": conn.auth,
        "password_set": bool(conn.password),
        "public_key": pub.read_text().strip() if pub.exists() else "",
        "token_required": bool(TOKEN),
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
        raise HTTPException(400, "informe a senha atual do Batocera (bootstrap, uma única vez)")
    try:
        msg = ssh_exec.install_public_key(conn)
    except Exception as exc:
        raise HTTPException(502, str(exc))
    conn.auth = "key"
    save_settings()
    store.add_event("ssh-key", f"chave instalada em {conn.host}")
    return {"ok": True, "message": msg}


@app.post("/api/connection/test")
def test_connection():
    rc, out, err = ssh("echo OK && hostname && (cat /etc/os-release | head -2 | tr '\n' ' ')", timeout=20)
    if rc != 0:
        raise HTTPException(502, f"falha SSH: {(err or out).strip()[-400:]}")
    return {"ok": True, "output": out.strip()[:300]}


# --------------------------------------------------------------- system info
@app.get("/api/system/info")
def system_info():
    script = (
        "echo ===PRETTY===; grep ^PRETTY_NAME= /etc/os-release; "
        "echo ===VERSION===; cat /usr/share/batocera/batocera.version 2>/dev/null; "
        "echo ===KERNEL===; uname -r; "
        "echo ===UPTIME===; cut -d' ' -f1 /proc/uptime; "
        "echo ===DF===; df -h /userdata | tail -1; "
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


@app.get("/api/audio")
def audio_devices():
    rc, out, _ = ssh("batocera-audio list 2>&1 | head -40", timeout=30)
    devices = []
    if rc == 0:
        for ln in out.splitlines():
            if not ln.strip():
                continue
            parts = ln.split("\t")
            devices.append({"id": parts[0].strip(),
                            "label": (parts[1].strip() if len(parts) > 1 else parts[0].strip())})
    current = None
    cf = fetch_conf()
    current = cf.get("audio.device")
    return {"devices": devices, "current": current}


# --------------------------------------------------------------- resolutions
def _parse_wlr_randr(text: str) -> list[dict]:
    outputs: list[dict] = []
    current: dict | None = None
    output_re = re.compile(r"^([A-Za-z0-9\-]+)\s")
    mode_re = re.compile(r"^\s+(\d+x\d+)\s+px,\s+([\d.]+)\s*Hz(.*)$")
    for line in text.splitlines():
        m = mode_re.match(line)
        if m and current is not None:
            current["modes"].append({
                "mode": m.group(1), "hz": float(m.group(2)),
                "preferred": "preferred" in m.group(3),
                "current": "current" in m.group(3),
            })
            continue
        m = output_re.match(line)
        if m and not line.startswith(" "):
            current = {"output": m.group(1), "modes": []}
            outputs.append(current)
    return outputs


@app.get("/api/system/resolutions")
def resolutions():
    env = ssh_exec.LABWC_ENV
    rc, out, _ = ssh(f"{env} wlr-randr 2>&1 | head -80", timeout=30)
    outputs = _parse_wlr_randr(out) if rc == 0 else []
    if not outputs:  # fallback: DRM sysfs modes
        rc2, out2, _ = ssh("cat /sys/class/drm/card0-HDMI-A-1/modes 2>/dev/null; "
                           "for f in /sys/class/drm/card*-*/status; do grep -l connected $f; done", timeout=30)
        modes = sorted(set(out2.splitlines()), reverse=True) if rc2 == 0 else []
        outputs = [{"output": "HDMI-A-1", "source": "drm-sysfs",
                    "modes": [{"mode": m, "hz": None, "preferred": m == modes[0] if modes else False,
                               "current": False} for m in modes]}]
    cf = ConfFile_cached()
    return {
        "outputs": outputs,
        "current": {
            "global.videomode": cf.get("global.videomode") if cf else None,
            "es.resolution": cf.get("es.resolution") if cf else None,
            "global.videooutput": cf.get("global.videooutput") if cf else None,
        },
    }


# --------------------------------------------------------------- batocera.conf
_conf_cache: tuple[float, conf_mod.ConfFile] | None = None


def ConfFile_cached() -> conf_mod.ConfFile | None:
    global _conf_cache
    now = time.time()
    if _conf_cache and now - _conf_cache[0] < 10:
        return _conf_cache[1]
    try:
        text = ssh_or_404(f"cat {conf_mod.CONF_PATH}", timeout=30)
    except Exception:
        return None
    cf = conf_mod.ConfFile(text)
    _conf_cache = (now, cf)
    return cf


def fetch_conf() -> conf_mod.ConfFile:
    text = ssh_or_404(f"cat {conf_mod.CONF_PATH}", timeout=30)
    return conf_mod.ConfFile(text)


def _backup_suffix() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "." + uuid.uuid4().hex[:6]


def write_conf(cf: conf_mod.ConfFile, reason: str) -> str:
    """Backup current conf on the box, then atomically replace it."""
    backup = f"{conf_mod.CONF_PATH}.bak.{_backup_suffix()}"
    tmp_local = DATA_DIR / "tmp" / "batocera.conf.new"
    tmp_local.parent.mkdir(parents=True, exist_ok=True)
    tmp_local.write_text(cf.to_text())
    remote_new = "/tmp/batocera.conf.new"
    ssh_exec.scp_upload(conn, tmp_local, remote_new, timeout=60)
    rc, out, err = ssh(
        f"cp -a {conf_mod.CONF_PATH} {backup} && "
        f"cp {remote_new} {conf_mod.CONF_PATH} && rm -f {remote_new} && echo BACKUP:{backup}")
    if rc != 0 or "BACKUP:" not in out:
        raise HTTPException(502, f"falha ao gravar batocera.conf: {(err or out).strip()[-300:]}")
    try:
        tmp_local.unlink()
    except OSError:
        pass
    store.add_event("config", f"{reason} (backup {backup})")
    global _conf_cache
    _conf_cache = (time.time(), cf)
    return backup


@app.get("/api/config")
def get_config():
    cf = fetch_conf()
    return {"values": cf.public_view(), "path": conf_mod.CONF_PATH}


class ConfigApplyIn(BaseModel):
    changes: dict[str, str | None]
    reason: str = "edição pela UI"


@app.post("/api/config/apply")
def apply_config(body: ConfigApplyIn):
    systems = set(ssh_or_404("ls /userdata/roms 2>/dev/null").split())
    cf = fetch_conf()
    before = conf_mod.ConfFile(cf.to_text())
    for key, value in body.changes.items():
        if not conf_mod.is_editable(key, systems):
            raise HTTPException(400, f"chave não editável pela UI: {key}")
        if value is not None:
            conf_mod.validate_value(key, value)
        cf.set(key, value)
    diff = before.diff(cf)
    if not diff:
        return {"ok": True, "changed": False, "diff": [], "message": "nenhuma mudança"}
    backup = write_conf(cf, body.reason)
    return {"ok": True, "changed": True, "diff": diff, "backup": backup}


@app.get("/api/config/backups")
def config_backups():
    out = ssh_or_404("ls -1t /userdata/system/batocera.conf.bak.* 2>/dev/null | head -20")
    return {"backups": [ln.strip() for ln in out.splitlines() if ln.strip()]}


class RollbackIn(BaseModel):
    backup: str


@app.post("/api/config/rollback")
def rollback_config(body: RollbackIn):
    if not re.fullmatch(r"/userdata/system/batocera\.conf\.bak\.[\w.\-]+", body.backup) \
            or ".." in body.backup:
        raise HTTPException(400, "backup inválido")
    suffix = _backup_suffix()
    rc, out, err = ssh(
        f"cp -a {conf_mod.CONF_PATH} {conf_mod.CONF_PATH}.bak.{suffix} && "
        f"cp {body.backup} {conf_mod.CONF_PATH} && echo OK")
    if rc != 0 or "OK" not in out:
        raise HTTPException(502, f"rollback falhou: {(err or out).strip()[-300:]}")
    global _conf_cache
    _conf_cache = None
    store.add_event("config", f"rollback para {body.backup} (backup prévio .bak.{suffix})")
    return {"ok": True, "message": f"restaurado de {body.backup}; backup pré-rollback .bak.{suffix}"}


class ResolutionIn(BaseModel):
    videomode: str | None = None
    es_resolution: str | None = None
    videooutput: str | None = None
    restart_es: bool = False


@app.post("/api/system/resolution")
def set_resolution(body: ResolutionIn):
    changes: dict[str, str | None] = {}
    if body.videomode and re.fullmatch(r"[A-Za-z0-9 x\-]+", body.videomode):
        changes["global.videomode"] = body.videomode
    if body.es_resolution and re.fullmatch(r"[A-Za-z0-9x\-]+", body.es_resolution):
        changes["es.resolution"] = body.es_resolution
    if body.videooutput and re.fullmatch(r"[A-Za-z0-9\-]+", body.videooutput):
        changes["global.videooutput"] = body.videooutput
    if not changes:
        raise HTTPException(400, "informe videomode, es_resolution e/ou videooutput válidos")
    result = apply_config(ConfigApplyIn(changes=changes, reason="resolução"))
    message = "resolução gravada no batocera.conf"
    if body.restart_es:
        message += "; " + restart_es()
    else:
        message += " (reinicie o EmulationStation para valer no menu; jogos usam na próxima abertura)"
    return {**result, "message": message}


def restart_es() -> str:
    rc, out, _ = ssh(
        "if command -v batocera-es-swissknife >/dev/null; then batocera-es-swissknife --restartCopy 2>&1 | tail -2; "
        "elif ls /etc/init.d/*emulationstation* >/dev/null 2>&1; then /etc/init.d/*emulationstation* restart 2>&1 | tail -2; "
        "else echo NO_RESTART_METHOD; fi", timeout=60)
    if "NO_RESTART_METHOD" in out:
        return "método automático não encontrado nesta build — reinicie pelo menu do ES (Start → Restart)"
    return f"restart do ES disparado: {(out or '').strip()[-160:]}"


@app.post("/api/power")
def power(body: dict):
    action = (body or {}).get("action", "")
    if action == "restart-es":
        return {"ok": True, "message": restart_es()}
    if action not in ("reboot", "shutdown"):
        raise HTTPException(400, "action deve ser reboot, shutdown ou restart-es")
    cmd = "reboot" if action == "reboot" else "poweroff"
    # SSH drops as the box goes down — rc here is not meaningful.
    try:
        ssh_exec.run(conn, cmd, timeout=15, password=conn.auth == "password")
    except Exception:
        pass
    store.add_event("power", action)
    return {"ok": True, "message": f"{action} disparado"}


# --------------------------------------------------------------- library
_SYSTEM_RE = re.compile(r"^[a-z0-9\-]+$")


@app.get("/api/systems")
def systems():
    out = ssh_or_404(
        "for d in /userdata/roms/*/; do s=$(basename $d); "
        "n=$(find $d -maxdepth 1 ! -name gamelist.xml ! -name _info.txt ! -name images ! -name videos 2>/dev/null | tail -n +2 | wc -l); "
        "echo \"$s $n\"; done | sort", timeout=120)
    result = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and _SYSTEM_RE.match(parts[0]):
            result.append({"system": parts[0], "count": int(parts[1])})
    return {"systems": result}


@app.get("/api/games/{system}")
def games(system: str):
    if not _SYSTEM_RE.match(system):
        raise HTTPException(400, "sistema inválido")
    out = ssh_or_404(f"ls -1 /userdata/roms/{system} 2>/dev/null | head -500", timeout=60)
    names = [ln for ln in out.splitlines() if ln and ln not in ("gamelist.xml", "_info.txt", "images", "videos")]
    return {"system": system, "games": names}


def _b64_cat(path: str) -> bytes | None:
    rc, out, _ = ssh(f"base64 -w0 '{path}' 2>/dev/null", timeout=30)
    if rc != 0 or not out.strip():
        return None
    try:
        return base64.b64decode(out.strip())
    except Exception:
        return None


@app.get("/api/ps3/installed")
def ps3_installed():
    base = "/userdata/system/configs/rpcs3/dev_hdd0/game"
    rc, out, _ = ssh(f"ls -1 {base} 2>/dev/null", timeout=30)
    if rc != 0:
        return {"titles": [], "note": "dev_hdd0/game ainda não existe (nenhum pacote instalado via RPCS3)"}
    titles = []
    for tid in [ln.strip() for ln in out.splitlines() if ln.strip()][:50]:
        info: dict = {"dir": tid}
        sfo = _b64_cat(f"{base}/{tid}/USRDIR/PARAM.SFO")
        if sfo:
            try:
                parsed = parsers.parse_sfo(sfo)
                info["TITLE_ID"] = parsed.get("TITLE_ID", tid)
                info["TITLE"] = parsed.get("TITLE", "")
                info["APP_VER"] = parsed.get("APP_VER", "")
                info["VERSION"] = parsed.get("VERSION", "")
            except Exception:
                info["TITLE_ID"] = tid
        else:
            info["TITLE_ID"] = tid
        titles.append(info)
    return {"titles": titles}


@app.get("/api/ps3/patches")
def ps3_patches():
    out = ssh_or_404(
        "echo == patches/ ==; ls -la /userdata/system/configs/rpcs3/patches/ 2>/dev/null | head -40; "
        "echo == config/*.yml ==; ls /userdata/system/configs/rpcs3/config/ 2>/dev/null | head -40; "
        "echo == gui ==; ls /userdata/system/configs/rpcs3/gui-config* /userdata/system/configs/rpcs3/*.yml 2>/dev/null | head",
        timeout=60)
    return {"inventory": out}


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
    upload_id: str
    platform: str  # rpcs3 | switch-eden | switch-ryujinx
    title_id: str | None = None
    game: str | None = None


def _staging_file(upload_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{16}", upload_id):
        raise HTTPException(400, "upload_id inválido")
    files = [p for p in (STAGING_DIR / upload_id).iterdir() if p.is_file()]
    if not files:
        raise HTTPException(404, "upload não encontrado (envie o arquivo de novo)")
    return files[0]


SWITCH_TARGETS = {
    "switch-eden": "/userdata/system/configs/eden/nand/system/Contents/registered",
    "switch-ryujinx": "/userdata/system/configs/Ryujinx/bis/system/Contents/registered",
}


@app.post("/api/install")
def install(body: InstallIn):
    src = _staging_file(body.upload_id)
    analysis = _analyze(src, src.name)
    title_id = body.title_id or analysis.get("title_id")
    def _sha256(p: Path) -> str:
        h = hashlib.sha256()
        with open(p, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    install_id = store.add_install(
        platform=body.platform, title_id=title_id, game=body.game,
        filename=src.name, sha256=_sha256(src), size=src.stat().st_size,
        status="running", detail="instalação iniciada", staging=str(src))

    if body.platform == "rpcs3":
        return _install_rpcs3(install_id, src, title_id)
    if body.platform in SWITCH_TARGETS:
        return _install_switch(install_id, src, body.platform, title_id)
    raise HTTPException(400, "plataforma deve ser rpcs3, switch-eden ou switch-ryujinx")


def _install_rpcs3(install_id: int, src: Path, title_id: str | None) -> dict:
    remote_dir = "/userdata/system/imports/rpcs3"
    ssh_or_404(f"mkdir -p {remote_dir}")
    remote = f"{remote_dir}/{src.name}"
    try:
        ssh_exec.scp_upload(conn, src, remote, timeout=3600)
    except Exception as exc:
        store.update_install(install_id, status="failed", detail=f"upload p/ box falhou: {exc}",
                             remote_files=[])
        raise HTTPException(502, str(exc))
    # rpcs3 --installpkg may keep a GUI dialog open (success or failure);
    # a timeout bounds it, and the title-dir check below is the real verdict.
    log_remote = f"/tmp/rpcs3-install-{install_id}.log"
    cmd = (f"{ssh_exec.LABWC_ENV} timeout 600 rpcs3 --installpkg '{remote}' "
           f"> {log_remote} 2>&1; echo RPCS3_RC=$?; tail -30 {log_remote}; rm -f {log_remote}")
    rc, out, err = ssh(cmd, timeout=700)
    combined = (out + err).strip()
    m = re.search(r"RPCS3_RC=(\d+)", combined)
    install_rc = int(m.group(1)) if m else -1
    verified = False
    if title_id:
        rc2, out2, _ = ssh(
            f"test -d /userdata/system/configs/rpcs3/dev_hdd0/game/{title_id} && echo EXISTS")
        verified = "EXISTS" in out2
    if verified:
        status = "installed-verified"
    elif install_rc == 0:
        status = "installed-unverified"
    else:
        status = "staged-unverified"
    detail = (f"pkg na box em {remote}; rpcs3 --installpkg rc={install_rc}; "
              + ("title dir confirmado em dev_hdd0/game" if verified
                 else "confirme abrindo o jogo no RPCS3 (a instalação pode ter ocorrido sem title dir novo, ex.: DLC/update)"))
    store.update_install(install_id, status=status, detail=detail[-1500:],
                         remote_files=[{"path": remote, "pre_existing": False}])
    src.unlink(missing_ok=True)
    return {"id": install_id, "status": status, "detail": detail, "output_tail": combined[-800:]}


def _install_switch(install_id: int, src: Path, platform: str, title_id: str | None) -> dict:
    target = SWITCH_TARGETS[platform]
    rc, out, err = ssh(f"test -d '{target}' && echo EXISTS || echo MISSING", timeout=30)
    if "EXISTS" not in out:
        store.update_install(install_id, status="failed",
                             detail=f"diretório registered não encontrado: {target}")
        raise HTTPException(502, f"emulador não detectado nesta box (sem {target}). "
                                 "Instale o addon correspondente no Batocera primeiro.")
    entries = parsers.parse_container(src)
    wanted = [e for e in entries if e.name.endswith((".nca", ".tik", ".cert"))]
    if not wanted:
        store.update_install(install_id, status="failed", detail="nenhum .nca/.tik/.cert no container")
        raise HTTPException(400, "container sem nenhum .nca — arquivo inválido para update/DLC?")
    _, existing_out, _ = ssh(f"ls -1 '{target}' 2>/dev/null", timeout=60)
    existing = set(existing_out.split())
    extract_dir = src.parent / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)
    remote_files = []
    try:
        for entry in wanted:
            local = parsers.extract_entry(src, entry, extract_dir / Path(entry.name).name)
            remote = f"{target}/{Path(entry.name).name}"
            ssh_exec.scp_upload(conn, local, remote, timeout=1800)
            remote_files.append({"path": remote, "pre_existing": Path(entry.name).name in existing})
    except Exception as exc:
        store.update_install(install_id, status="failed", detail=f"cópia p/ registered falhou: {exc}",
                             remote_files=remote_files)
        raise HTTPException(502, str(exc))
    detail = (f"{len(remote_files)} arquivo(s) copiados para {target} "
              f"({sum(1 for r in remote_files if r['pre_existing'])} já existiam). "
              "Abra o jogo no emulador para confirmar que o update/DLC foi reconhecido.")
    store.update_install(install_id, status="copied-unverified", detail=detail,
                         remote_files=remote_files)
    shutil.rmtree(extract_dir, ignore_errors=True)
    src.unlink(missing_ok=True)
    return {"id": install_id, "status": "copied-unverified", "detail": detail,
            "count": len(remote_files)}


@app.post("/api/installs/{install_id}/rollback")
def rollback_install(install_id: int):
    rec = store.get_install(install_id)
    if not rec:
        raise HTTPException(404, "instalação não encontrada")
    deleted = []
    for rf in rec.get("remote_files") or []:
        if rf.get("pre_existing"):
            continue
        path = rf.get("path", "")
        if not re.fullmatch(r"/userdata/[\w\-./ ]+", path):
            continue
        ssh(f"rm -f '{path}'", timeout=60)
        deleted.append(path)
    store.update_install(install_id, status="rolled-back",
                         detail=f"rollback removeu {len(deleted)} arquivo(s) não pré-existentes")
    return {"ok": True, "deleted": deleted,
            "message": "arquivos copiados por esta instalação foram removidos; "
                       "dados já instalados dentro do emulador (ex.: dev_hdd0 do RPCS3) não são apagados"}


@app.get("/api/ledger")
def ledger():
    return {"installs": store.list_installs(), "events": store.list_events(50)}


@app.get("/api/logs/{name}")
def logs(name: str, lines: int = 120):
    allowed = {
        "es": "/userdata/system/logs/es_launch_stderr.log",
        "display": "/userdata/system/logs/display.log",
        "rpcs3": "/userdata/system/logs/rpcs3.log",
    }
    if name not in allowed:
        raise HTTPException(400, "log deve ser es, display ou rpcs3")
    lines = max(10, min(int(lines), 1000))
    out = ssh_or_404(f"tail -n {lines} '{allowed[name]}' 2>/dev/null || echo '(sem log)'", timeout=30)
    return {"log": out[-20000:]}


# --------------------------------------------------------------- static
STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")
