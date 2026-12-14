"""SQLite ledger: installs, config backups/changes, staging uploads."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

_LOCK = threading.Lock()


class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS installs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    platform TEXT NOT NULL,
                    title_id TEXT,
                    game TEXT,
                    filename TEXT,
                    sha256 TEXT,
                    size INTEGER,
                    status TEXT NOT NULL,
                    detail TEXT,
                    remote_files TEXT,
                    staging TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    kind TEXT NOT NULL,
                    detail TEXT
                );
                CREATE TABLE IF NOT EXISTS extras (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    kind TEXT NOT NULL,
                    name TEXT NOT NULL,
                    version TEXT,
                    sha256 TEXT,
                    detail TEXT,
                    paths TEXT,
                    status TEXT NOT NULL
                );
                """
            )

    def add_install(self, **kw) -> int:
        with _LOCK, self.conn:
            cur = self.conn.execute(
                "INSERT INTO installs (ts, platform, title_id, game, filename, "
                "sha256, size, status, detail, remote_files, staging) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    time.time(),
                    kw.get("platform", ""),
                    kw.get("title_id"),
                    kw.get("game"),
                    kw.get("filename"),
                    kw.get("sha256"),
                    kw.get("size"),
                    kw.get("status", ""),
                    kw.get("detail"),
                    json.dumps(kw.get("remote_files") or []),
                    kw.get("staging"),
                ),
            )
            return int(cur.lastrowid)

    def update_install(self, install_id: int, **kw) -> None:
        cols = {k: v for k, v in kw.items() if k in ("status", "detail", "remote_files", "title_id", "game")}
        if "remote_files" in cols:
            cols["remote_files"] = json.dumps(cols["remote_files"] or [])
        if not cols:
            return
        sets = ", ".join(f"{k}=?" for k in cols)
        with _LOCK, self.conn:
            self.conn.execute(
                f"UPDATE installs SET {sets} WHERE id=?",  # nosec B608 - whitelisted columns
                (*cols.values(), install_id),
            )

    def get_install(self, install_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM installs WHERE id=?", (install_id,)).fetchone()
        return self._row(row) if row else None

    def find_by_sha(self, platform: str, sha256: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM installs WHERE platform=? AND sha256=? ORDER BY id DESC LIMIT 1",
            (platform, sha256),
        ).fetchone()
        return self._row(row) if row else None

    def list_installs(self, limit: int = 100) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM installs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._row(r) for r in rows]

    def add_event(self, kind: str, detail: str) -> None:
        with _LOCK, self.conn:
            self.conn.execute(
                "INSERT INTO events (ts, kind, detail) VALUES (?,?,?)", (time.time(), kind, detail)
            )

    def list_events(self, limit: int = 100) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{"id": r["id"], "ts": r["ts"], "kind": r["kind"], "detail": r["detail"]} for r in rows]

    def add_extra(
        self,
        kind: str,
        name: str,
        version: str = "",
        sha256: str = "",
        detail: str = "",
        paths: list | None = None,
        status: str = "installed",
    ) -> int:
        with _LOCK, self.conn:
            cur = self.conn.execute(
                "INSERT INTO extras (ts, kind, name, version, sha256, detail, paths, status) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (time.time(), kind, name, version, sha256, detail, json.dumps(paths or []), status),
            )
            return int(cur.lastrowid)

    def list_extras(self, limit: int = 100) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM extras ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["paths"] = json.loads(d.get("paths") or "[]")
            except json.JSONDecodeError:
                d["paths"] = []
            out.append(d)
        return out

    def latest_extra(self, name: str) -> dict | None:
        rows = self.list_extras(200)
        for r in rows:
            if r["name"] == name:
                return r
        return None

    def set_extra_status(self, extra_id: int, status: str, detail: str = "") -> None:
        with _LOCK, self.conn:
            self.conn.execute("UPDATE extras SET status=?, detail=? WHERE id=?", (status, detail, extra_id))

    @staticmethod
    def _row(r: sqlite3.Row) -> dict:
        d = dict(r)
        try:
            d["remote_files"] = json.loads(d.get("remote_files") or "[]")
        except json.JSONDecodeError:
            d["remote_files"] = []
        return d
