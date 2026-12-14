"""SSH/SCP execution against the Batocera box.

Auth modes:
- key (preferred): generated ed25519 keypair in /data/ssh, installed once
  with the bootstrap password (default Batocera root/linux) and then used
  passwordless. The bootstrap password is never stored on disk except in
  the optional settings password field (0600) if the user insists.
- password: SSH_ASKPASS with a temp script under /data/tmp (0700 dir),
  used only for the one-time key install and as fallback.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

DATA_DIR = Path(os.environ.get("BATOCERA_CONTROL_DATA", "/data"))
SSH_DIR = DATA_DIR / "ssh"
TMP_DIR = DATA_DIR / "tmp"
MUX_DIR = Path(tempfile.gettempdir()) / "batocera-control-mux"
MUX_LOCK = threading.Lock()

# Labwc (Wayland compositor) session on Batocera 44: socket at /run/wayland-0.
LABWC_ENV = "WAYLAND_DISPLAY=wayland-0 XDG_RUNTIME_DIR=/run"


@dataclass
class Connection:
    host: str = "192.168.0.181"
    user: str = "root"
    port: int = 22
    auth: str = "key"  # key | password
    password: str = ""  # only used in-memory / askpass; redacted everywhere
    extra: dict = field(default_factory=dict)


def ensure_keypair() -> tuple[Path, Path]:
    SSH_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    priv = SSH_DIR / "id_ed25519"
    pub = SSH_DIR / "id_ed25519.pub"
    if not priv.exists():
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(priv), "-C", "batocera-control"],
            check=True,
            capture_output=True,
            timeout=30,
        )
    # Kubernetes fsGroup can widen modes when the pod restarts; OpenSSH
    # refuses private keys readable by the group, so enforce it every time.
    priv.chmod(0o600)
    if pub.exists():
        pub.chmod(0o644)
    return priv, pub


def _control_path(conn: Connection) -> str:
    ident = f"{conn.user}@{conn.host}:{conn.port}".encode()
    return str(MUX_DIR / f"{hashlib.sha256(ident).hexdigest()[:16]}.sock")


def _mux_args(conn: Connection) -> list[str]:
    # Dropbear on the box delays its banner ~5 s for pod IPs (mDNS reverse
    # lookup). Reusing one authenticated connection keeps later commands fast.
    return [
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPath={_control_path(conn)}",
        "-o",
        "ControlPersist=1h",
    ]


def _key_args(conn: Connection) -> tuple[list[str], dict]:
    priv, _ = ensure_keypair()
    args = [
        "ssh",
        "-p",
        str(conn.port),
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        f"UserKnownHostsFile={SSH_DIR / 'known_hosts'}",
        "-o",
        "ConnectTimeout=10",
        "-i",
        str(priv),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
    ]
    return args, dict(os.environ)


def _ensure_master(conn: Connection) -> None:
    if conn.auth != "key" or not conn.host:
        return
    MUX_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = Path(_control_path(conn))
    if path.exists():
        return
    with MUX_LOCK:
        if path.exists():
            return
        args, env = _key_args(conn)
        args += _mux_args(conn) + [f"{conn.user}@{conn.host}", "true"]
        try:
            subprocess.run(args, capture_output=True, text=True, timeout=20, env=env)
        except Exception:
            pass


def warm_up(conn: Connection) -> None:
    """Open the shared key connection in the background at startup."""
    _ensure_master(conn)


def _base_ssh_args(conn: Connection, password: bool) -> tuple[list[str], dict]:
    env = dict(os.environ)
    if password:
        args = [
            "ssh",
            "-p",
            str(conn.port),
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            f"UserKnownHostsFile={SSH_DIR / 'known_hosts'}",
            "-o",
            "ConnectTimeout=10",
        ]
        TMP_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        askpass = TMP_DIR / "askpass.sh"
        askpass.write_text("#!/bin/sh\nprintf '%s' \"$BATOCERA_SSH_PASSWORD\"\n")
        askpass.chmod(0o700)
        env["SSH_ASKPASS"] = str(askpass)
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env["BATOCERA_SSH_PASSWORD"] = conn.password
        args += [
            "-o",
            "BatchMode=no",
            "-o",
            "PreferredAuthentications=password",
            "-o",
            "PubkeyAuthentication=no",
        ]
        return args, env
    _ensure_master(conn)
    args, env = _key_args(conn)
    args += _mux_args(conn)
    return args, env


def run(conn: Connection, remote_cmd: str, timeout: int = 60, password: bool = False) -> tuple[int, str, str]:
    args, env = _base_ssh_args(conn, password)
    args += [f"{conn.user}@{conn.host}", remote_cmd]
    proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
    return proc.returncode, proc.stdout, proc.stderr


def scp_upload(conn: Connection, local: Path, remote: str, timeout: int = 1800) -> None:
    priv, _ = ensure_keypair()
    _ensure_master(conn)
    args = (
        [
            "scp",
            "-P",
            str(conn.port),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            f"UserKnownHostsFile={SSH_DIR / 'known_hosts'}",
            "-i",
            str(priv),
            "-o",
            "IdentitiesOnly=yes",
        ]
        + _mux_args(conn)
        + [
            str(local),
            f"{conn.user}@{conn.host}:{remote}",
        ]
    )
    proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"scp failed: {proc.stderr.strip()[-500:]}")


def scp_download(conn: Connection, remote: str, local: Path, timeout: int = 1800) -> None:
    priv, _ = ensure_keypair()
    local.parent.mkdir(parents=True, exist_ok=True)
    _ensure_master(conn)
    args = (
        [
            "scp",
            "-P",
            str(conn.port),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            f"UserKnownHostsFile={SSH_DIR / 'known_hosts'}",
            "-i",
            str(priv),
            "-o",
            "IdentitiesOnly=yes",
        ]
        + _mux_args(conn)
        + [
            f"{conn.user}@{conn.host}:{remote}",
            str(local),
        ]
    )
    proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"scp download failed: {proc.stderr.strip()[-500:]}")


def install_public_key(conn: Connection) -> str:
    _, pub = ensure_keypair()
    pubkey = pub.read_text().strip()
    # Batocera 44: dropbear reads /userdata/system/.ssh/authorized_keys
    # (verified empirically; /root/.ssh and /userdata/system/ssh are kept
    # as harmless fallbacks).
    remote = (
        "mkdir -p /root/.ssh /userdata/system/ssh && "
        "mkdir -p -m 0700 /userdata/system/.ssh && "
        f"touch /root/.ssh/authorized_keys /userdata/system/ssh/authorized_keys /userdata/system/.ssh/authorized_keys && "
        f"grep -qxF '{pubkey}' /root/.ssh/authorized_keys || "
        f"echo '{pubkey}' >> /root/.ssh/authorized_keys; "
        f"grep -qxF '{pubkey}' /userdata/system/ssh/authorized_keys || "
        f"echo '{pubkey}' >> /userdata/system/ssh/authorized_keys; "
        f"grep -qxF '{pubkey}' /userdata/system/.ssh/authorized_keys || "
        f"echo '{pubkey}' >> /userdata/system/.ssh/authorized_keys; "
        "chmod 600 /root/.ssh/authorized_keys /userdata/system/ssh/authorized_keys /userdata/system/.ssh/authorized_keys; "
        "chmod 700 /userdata/system/.ssh; "
        "echo KEY_INSTALLED"
    )
    rc, out, err = run(conn, remote, timeout=30, password=bool(conn.password))
    if rc != 0 or "KEY_INSTALLED" not in out:
        raise RuntimeError(f"failed to install key: {(err or out).strip()[-300:]}")
    conn.auth = "key"
    conn.password = ""
    # Verify passwordless login works.
    rc, out, err = run(conn, "echo KEY_OK", timeout=15)
    if "KEY_OK" not in out:
        raise RuntimeError(
            "key installed but passwordless login failed; "
            "check whether dropbear reads authorized_keys (README Phase 0)"
        )
    return "Key installed and passwordless login confirmed."
