"""Multi-tenant SQLite platform store + encrypted BYOK secrets vault (Fase 5)."""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import os
import secrets
import shutil
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .spec import validate_spec
from .trace import spec_hash


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class SecretVault:
    """Encrypt-then-MAC vault using openssl AES-256-CBC (PBKDF2 via pass_fds) + HMAC-SHA256.

    MAC is bound to `tenant_id:secret_name` so ciphertext cannot be tampered with or swapped across tenants.
    Master passphrase is passed via OS pipe fd (never argv or child environment).
    """

    def __init__(self, master_key: str) -> None:
        if not master_key or len(master_key) < 16:
            raise ValueError("master_key must be at least 16 characters")
        self._openssl = shutil.which("openssl")
        if not self._openssl:
            raise RuntimeError("'openssl' not found; cannot encrypt secrets")
        self._enc_pass = hashlib.sha256(f"enc:{master_key}".encode("utf-8")).hexdigest().encode("ascii") + b"\n"
        self._mac_key = hashlib.sha256(f"mac:{master_key}".encode("utf-8")).digest()

    def _run_openssl(self, args: list[str], data: bytes) -> bytes:
        r_fd, w_fd = os.pipe()
        try:
            os.write(w_fd, self._enc_pass)
            os.close(w_fd)
            w_fd = -1
            proc = subprocess.run(
                [self._openssl, *args, "-pass", f"fd:{r_fd}"],
                input=data,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=(r_fd,),
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError("secret vault cryptographic operation failed")
            return proc.stdout
        finally:
            if w_fd != -1:
                os.close(w_fd)
            os.close(r_fd)

    def _mac(self, tenant_id: str, name: str, ciphertext: bytes) -> bytes:
        aad = f"{tenant_id}\x00{name}\x00".encode("utf-8")
        return hmac.new(self._mac_key, aad + ciphertext, hashlib.sha256).digest()

    def encrypt(self, tenant_id: str, name: str, plaintext: str) -> str:
        ct = self._run_openssl(
            ["enc", "-aes-256-cbc", "-pbkdf2", "-iter", "100000", "-salt"],
            plaintext.encode("utf-8"),
        )
        tag = self._mac(tenant_id, name, ct)
        return base64.b64encode(tag + ct).decode("ascii")

    def decrypt(self, tenant_id: str, name: str, blob: str) -> str:
        raw = base64.b64decode(blob.encode("ascii"))
        if len(raw) <= 32:
            raise ValueError("corrupt secret blob")
        tag, ct = raw[:32], raw[32:]
        expected = self._mac(tenant_id, name, ct)
        if not hmac.compare_digest(tag, expected):
            raise PermissionError("secret integrity/tenant verification failed")
        pt = self._run_openssl(["enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "100000"], ct)
        return pt.decode("utf-8")


def load_or_create_master_key(base_dir: str | Path) -> str:
    env_key = os.environ.get("HAFS_MASTER_KEY")
    if env_key:
        return env_key
    key_file = Path(base_dir) / ".hafs" / "master.key"
    if key_file.is_file():
        return key_file.read_text(encoding="utf-8").strip()
    key_file.parent.mkdir(parents=True, exist_ok=True)
    generated = secrets.token_hex(32)
    fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (generated + "\n").encode("ascii"))
    finally:
        os.close(fd)
    return generated


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS tenants (
    id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS secrets (
    tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    ciphertext TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, name)
);

CREATE TABLE IF NOT EXISTS harnesses (
    tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    spec_hash TEXT NOT NULL,
    spec_yaml TEXT NOT NULL,
    is_public INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, name, version)
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    harness_name TEXT NOT NULL,
    harness_version INTEGER NOT NULL,
    profile TEXT NOT NULL,
    status TEXT NOT NULL,
    steps INTEGER NOT NULL,
    total_tokens INTEGER NOT NULL,
    total_cost_usd REAL NOT NULL,
    trace_path TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


class PlatformStore:
    """Tenant-isolated SQLite store for harnesses, versions, encrypted secrets, and run history."""

    def __init__(self, db_path: str | Path, *, master_key: str | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        mk = master_key or load_or_create_master_key(self.db_path.parent.parent if self.db_path.parent.name == ".hafs" else self.db_path.parent)
        self.vault = SecretVault(mk)
        with self._conn() as con:
            con.executescript(SCHEMA_SQL)

    def _conn(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        return con

    # --- Tenants ---

    def create_tenant(self, tenant_id: str) -> str:
        if not tenant_id or not all(c.isalnum() or c in "-_" for c in tenant_id):
            raise ValueError("tenant_id hanya boleh berisi huruf, angka, '-', dan '_'")
        raw_token = "hafs_" + secrets.token_urlsafe(24)
        with self._conn() as con:
            try:
                con.execute(
                    "INSERT INTO tenants(id, token_hash, created_at) VALUES (?, ?, ?)",
                    (tenant_id, _sha256(raw_token), _now_iso()),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"tenant '{tenant_id}' sudah ada") from exc
        return raw_token

    def authenticate(self, raw_token: str) -> str | None:
        if not raw_token:
            return None
        with self._conn() as con:
            row = con.execute("SELECT id FROM tenants WHERE token_hash = ?", (_sha256(raw_token),)).fetchone()
            return str(row["id"]) if row else None

    def tenant_exists(self, tenant_id: str) -> bool:
        with self._conn() as con:
            row = con.execute("SELECT 1 FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
            return row is not None

    # --- Encrypted Secrets ---

    def set_secret(self, tenant_id: str, name: str, value: str) -> None:
        if not name or not all(c.isalnum() or c in "-_" for c in name):
            raise ValueError("nama secret tidak valid")
        if not value:
            raise ValueError("nilai secret tidak boleh kosong")
        blob = self.vault.encrypt(tenant_id, name, value)
        with self._conn() as con:
            con.execute(
                """INSERT INTO secrets(tenant_id, name, ciphertext, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(tenant_id, name) DO UPDATE SET ciphertext=excluded.ciphertext, updated_at=excluded.updated_at""",
                (tenant_id, name, blob, _now_iso()),
            )

    def get_secret(self, tenant_id: str, name: str) -> str:
        with self._conn() as con:
            row = con.execute(
                "SELECT ciphertext FROM secrets WHERE tenant_id = ? AND name = ?",
                (tenant_id, name),
            ).fetchone()
        if row is None:
            raise KeyError(f"secret '{name}' tidak ditemukan untuk tenant '{tenant_id}'")
        return self.vault.decrypt(tenant_id, name, str(row["ciphertext"]))

    def list_secrets(self, tenant_id: str) -> list[dict[str, str]]:
        with self._conn() as con:
            rows = con.execute(
                "SELECT name, updated_at FROM secrets WHERE tenant_id = ? ORDER BY name",
                (tenant_id,),
            ).fetchall()
        return [{"name": str(r["name"]), "updated_at": str(r["updated_at"])} for r in rows]

    def delete_secret(self, tenant_id: str, name: str) -> bool:
        with self._conn() as con:
            cur = con.execute("DELETE FROM secrets WHERE tenant_id = ? AND name = ?", (tenant_id, name))
            return cur.rowcount > 0

    # --- Versioned Harnesses & Public Forking ---

    def push_harness(self, tenant_id: str, spec: dict[str, Any], *, public: bool = False) -> dict[str, Any]:
        validated = validate_spec(spec)
        name = validated["name"]
        sh = spec_hash(validated)
        spec_yaml = yaml.safe_dump(validated, sort_keys=False, allow_unicode=True)
        with self._conn() as con:
            row = con.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM harnesses WHERE tenant_id = ? AND name = ?",
                (tenant_id, name),
            ).fetchone()
            next_v = int(row["v"]) + 1
            con.execute(
                """INSERT INTO harnesses(tenant_id, name, version, spec_hash, spec_yaml, is_public, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (tenant_id, name, next_v, sh, spec_yaml, 1 if public else 0, _now_iso()),
            )
        return {"tenant_id": tenant_id, "name": name, "version": next_v, "spec_hash": sh, "public": public}

    def get_harness(self, tenant_id: str, name: str, *, version: int | None = None) -> dict[str, Any]:
        with self._conn() as con:
            if version is None:
                row = con.execute(
                    "SELECT * FROM harnesses WHERE tenant_id = ? AND name = ? ORDER BY version DESC LIMIT 1",
                    (tenant_id, name),
                ).fetchone()
            else:
                row = con.execute(
                    "SELECT * FROM harnesses WHERE tenant_id = ? AND name = ? AND version = ?",
                    (tenant_id, name, version),
                ).fetchone()
        if row is None:
            raise FileNotFoundError(f"harness '{name}' tidak ditemukan untuk tenant '{tenant_id}'")
        return {
            "tenant_id": str(row["tenant_id"]),
            "name": str(row["name"]),
            "version": int(row["version"]),
            "spec_hash": str(row["spec_hash"]),
            "spec": yaml.safe_load(str(row["spec_yaml"])),
            "public": bool(row["is_public"]),
            "created_at": str(row["created_at"]),
        }

    def list_harnesses(self, tenant_id: str) -> list[dict[str, Any]]:
        with self._conn() as con:
            rows = con.execute(
                """SELECT h.name, h.version, h.spec_hash, h.is_public, h.created_at
                   FROM harnesses h
                   INNER JOIN (
                       SELECT name, MAX(version) AS mv FROM harnesses WHERE tenant_id = ? GROUP BY name
                   ) latest ON h.name = latest.name AND h.version = latest.mv
                   WHERE h.tenant_id = ?
                   ORDER BY h.name""",
                (tenant_id, tenant_id),
            ).fetchall()
        return [
            {
                "name": str(r["name"]),
                "version": int(r["version"]),
                "spec_hash": str(r["spec_hash"]),
                "public": bool(r["is_public"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    def list_public_harnesses(self) -> list[dict[str, Any]]:
        with self._conn() as con:
            rows = con.execute(
                """SELECT h.tenant_id, h.name, h.version, h.spec_hash, h.created_at
                   FROM harnesses h
                   INNER JOIN (
                       SELECT tenant_id, name, MAX(version) AS mv
                       FROM harnesses WHERE is_public = 1 GROUP BY tenant_id, name
                   ) latest ON h.tenant_id = latest.tenant_id AND h.name = latest.name AND h.version = latest.mv
                   WHERE h.is_public = 1
                   ORDER BY h.tenant_id, h.name"""
            ).fetchall()
        return [
            {
                "tenant_id": str(r["tenant_id"]),
                "name": str(r["name"]),
                "version": int(r["version"]),
                "spec_hash": str(r["spec_hash"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    def fork_harness(
        self,
        src_tenant: str,
        src_name: str,
        dst_tenant: str,
        *,
        dst_name: str | None = None,
        src_version: int | None = None,
    ) -> dict[str, Any]:
        src = self.get_harness(src_tenant, src_name, version=src_version)
        if src_tenant != dst_tenant and not src["public"]:
            raise PermissionError(f"harness '{src_tenant}/{src_name}' bersifat privat dan tidak bisa di-fork")
        forked_spec = copy.deepcopy(src["spec"])
        if dst_name:
            forked_spec["name"] = dst_name
        return self.push_harness(dst_tenant, forked_spec, public=False)

    # --- Runs ---

    def record_run(
        self,
        tenant_id: str,
        harness_name: str,
        harness_version: int,
        profile: str,
        *,
        status: str,
        steps: int,
        total_tokens: int,
        total_cost_usd: float,
        trace_path: str | Path,
    ) -> int:
        with self._conn() as con:
            cur = con.execute(
                """INSERT INTO runs(tenant_id, harness_name, harness_version, profile, status, steps, total_tokens, total_cost_usd, trace_path, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (tenant_id, harness_name, harness_version, profile, status, steps, total_tokens, total_cost_usd, str(trace_path), _now_iso()),
            )
            return int(cur.lastrowid or 0)

    def list_runs(self, tenant_id: str, *, harness_name: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        with self._conn() as con:
            if harness_name:
                rows = con.execute(
                    "SELECT * FROM runs WHERE tenant_id = ? AND harness_name = ? ORDER BY id DESC LIMIT ?",
                    (tenant_id, harness_name, limit),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT * FROM runs WHERE tenant_id = ? ORDER BY id DESC LIMIT ?",
                    (tenant_id, limit),
                ).fetchall()
        return [dict(r) for r in rows]
