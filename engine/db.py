"""SaaS 存储层：SQLite(WAL) + 迁移。

表结构刻意不用 SQLite 专有语法，以后要迁 Postgres 时不用重写业务代码。
local 模式下本模块不会被打开（server 只在 saas 模式初始化）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SCHEMA_VERSION = 1

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, at REAL)""",
    """CREATE TABLE IF NOT EXISTS users(
        id TEXT PRIMARY KEY, email TEXT, name TEXT, avatar TEXT,
        role TEXT NOT NULL DEFAULT 'user', status TEXT NOT NULL DEFAULT 'active',
        plan TEXT NOT NULL DEFAULT 'free',
        created_at REAL, last_login_at REAL, last_ip TEXT, trial_ends_at REAL)""",
    """CREATE TABLE IF NOT EXISTS identities(
        id TEXT PRIMARY KEY, user_id TEXT NOT NULL, provider TEXT NOT NULL,
        provider_uid TEXT NOT NULL, email TEXT, created_at REAL,
        UNIQUE(provider, provider_uid))""",
    """CREATE TABLE IF NOT EXISTS sessions(
        token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL,
        created_at REAL, expires_at REAL, revoked_at REAL, ip TEXT, ua TEXT)""",
    """CREATE TABLE IF NOT EXISTS workspaces(
        id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, name TEXT, root TEXT,
        created_at REAL)""",
    """CREATE TABLE IF NOT EXISTS plans(
        code TEXT PRIMARY KEY, name TEXT, price_cents INTEGER, currency TEXT,
        interval TEXT, limits TEXT)""",
    """CREATE TABLE IF NOT EXISTS subscriptions(
        id TEXT PRIMARY KEY, user_id TEXT NOT NULL, plan TEXT NOT NULL,
        status TEXT NOT NULL, period_start REAL, period_end REAL,
        provider TEXT, provider_ref TEXT, created_at REAL)""",
    """CREATE TABLE IF NOT EXISTS orders(
        id TEXT PRIMARY KEY, user_id TEXT NOT NULL, amount_cents INTEGER,
        currency TEXT, provider TEXT, provider_ref TEXT, plan TEXT,
        status TEXT, created_at REAL)""",
    """CREATE TABLE IF NOT EXISTS usage_events(
        id TEXT PRIMARY KEY, user_id TEXT NOT NULL, kind TEXT NOT NULL,
        qty REAL NOT NULL, meta TEXT, created_at REAL)""",
    """CREATE TABLE IF NOT EXISTS quota_counters(
        user_id TEXT NOT NULL, kind TEXT NOT NULL, period_start REAL NOT NULL,
        period_end REAL, used REAL NOT NULL DEFAULT 0,
        PRIMARY KEY(user_id, kind, period_start))""",
    """CREATE TABLE IF NOT EXISTS jobs(
        id TEXT PRIMARY KEY, user_id TEXT NOT NULL, ws_id TEXT,
        kind TEXT NOT NULL, status TEXT NOT NULL, progress REAL DEFAULT 0,
        stage TEXT, params TEXT, result TEXT, error TEXT, gpu_sec REAL,
        queued_at REAL, started_at REAL, ended_at REAL)""",
    """CREATE TABLE IF NOT EXISTS redeem_codes(
        code TEXT PRIMARY KEY, plan TEXT NOT NULL, days INTEGER NOT NULL,
        max_uses INTEGER DEFAULT 1, used INTEGER DEFAULT 0,
        expires_at REAL, batch TEXT, created_at REAL)""",
    """CREATE TABLE IF NOT EXISTS feature_flags(
        key TEXT PRIMARY KEY, enabled INTEGER DEFAULT 1,
        scope TEXT DEFAULT 'all', value TEXT)""",
    """CREATE TABLE IF NOT EXISTS audit_logs(
        id TEXT PRIMARY KEY, actor_id TEXT, action TEXT, target TEXT,
        meta TEXT, ip TEXT, ua TEXT, created_at REAL)""",
    """CREATE TABLE IF NOT EXISTS email_codes(
        email TEXT PRIMARY KEY, code_hash TEXT, expires_at REAL,
        tries INTEGER DEFAULT 0, sent_at REAL, ip TEXT)""",
    """CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT)""",
    "CREATE INDEX IF NOT EXISTS ix_sessions_user ON sessions(user_id)",
    "CREATE INDEX IF NOT EXISTS ix_jobs_user ON jobs(user_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_usage_user ON usage_events(user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_audit_at ON audit_logs(created_at)",
]

_local = threading.local()
_init_lock = threading.Lock()
_ready = False


def root_dir() -> str:
    r = os.environ.get("STEMLAB_SAAS_ROOT") or os.path.join(BASE, "data", "_saas")
    return os.path.abspath(r)


def db_path() -> str:
    return os.environ.get("STEMLAB_DB") or os.path.join(root_dir(), "app.db")


def conn() -> sqlite3.Connection:
    c = getattr(_local, "c", None)
    if c is None:
        os.makedirs(os.path.dirname(db_path()), exist_ok=True)
        c = sqlite3.connect(db_path(), timeout=15, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA busy_timeout=15000")
        c.execute("PRAGMA foreign_keys=ON")
        _local.c = c
    return c


def init() -> None:
    global _ready
    with _init_lock:
        if _ready:
            return
        c = conn()
        for sql in SCHEMA:
            c.execute(sql)
        row = c.execute("SELECT MAX(version) v FROM schema_migrations").fetchone()
        if not row or row["v"] is None:
            c.execute("INSERT INTO schema_migrations(version, at) VALUES(?,?)",
                      (SCHEMA_VERSION, time.time()))
        _ready = True


def q(sql: str, args=()) -> list[dict]:
    init()
    return [dict(r) for r in conn().execute(sql, args).fetchall()]


def one(sql: str, args=()) -> dict | None:
    r = q(sql, args)
    return r[0] if r else None


def x(sql: str, args=()) -> int:
    init()
    cur = conn().execute(sql, args)
    return cur.rowcount


def jload(s, default=None):
    if s in (None, ""):
        return default
    try:
        return json.loads(s)
    except Exception:
        return default


def jdump(v) -> str:
    return json.dumps(v, ensure_ascii=False)


def now() -> float:
    return time.time()
