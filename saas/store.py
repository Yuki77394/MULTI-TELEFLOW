"""
saas/store.py
─────────────
Schema + CRUD for the SaaS control database (tenants, users, memberships,
plans, subscriptions, audit log, onboarding records, channel checks).

Works on BOTH existing backends (SQLite file / MongoDB) by reusing the
connection globals from ``database.database`` — the SaaS layer therefore adds
no new dependency and no second source of truth. Like the engine layer, every
function is synchronous and short-lived; async callers wrap it with
``core.db_async.db_call``.

Multi-tenancy rules enforced here:
  * every tenant-owned row carries ``tenant_id``;
  * customer-facing reads always filter by tenant;
  * mutations validate the acting tenant in the WHERE clause (defence in depth
    on top of the UI-level guards).
"""
import json
import sqlite3
import time

from database import database as _db
from core.logger import logger

TENANT_ACTIVE = "active"
TENANT_SUSPENDED = "suspended"     # paused by the platform owner
TENANT_DISABLED = "disabled"       # permanently closed, data preserved

USER_ACTIVE = "active"
USER_BLOCKED = "blocked"

ROLE_OWNER = "owner"               # platform operator
ROLE_CUSTOMER = "customer"

SUB_PENDING = "pending"          # plan requested by the customer, awaiting the owner
SUB_TRIAL = "trial"
SUB_ACTIVE = "active"
SUB_EXPIRED = "expired"
SUB_REJECTED = "rejected"         # the owner declined the customer's plan request
SUB_SUSPENDED = "suspended"        # paused for payment/admin reasons, restorable
SUB_CANCELLED = "cancelled"


def _now():
    return int(time.time())


# ─── schema ────────────────────────────────────────────────────────────────

SAAS_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS saas_tenants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at INTEGER NOT NULL,
    notes TEXT
);
CREATE TABLE IF NOT EXISTS saas_users (
    telegram_id INTEGER PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    role TEXT NOT NULL DEFAULT 'customer',
    status TEXT NOT NULL DEFAULT 'active',
    created_at INTEGER NOT NULL,
    last_seen_at INTEGER
);
CREATE TABLE IF NOT EXISTS saas_memberships (
    user_id INTEGER NOT NULL,
    tenant_id INTEGER NOT NULL,
    role TEXT NOT NULL DEFAULT 'admin',
    created_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, tenant_id)
);
CREATE TABLE IF NOT EXISTS saas_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    max_routes INTEGER NOT NULL DEFAULT 3,
    trial_days INTEGER NOT NULL DEFAULT 0,
    price_note TEXT,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id INTEGER NOT NULL,
    plan_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    current_period_start INTEGER,
    current_period_end INTEGER,
    cancelled_at INTEGER,
    updated_at INTEGER,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_saas_subscriptions_tenant
    ON saas_subscriptions(tenant_id, id);
CREATE TABLE IF NOT EXISTS saas_audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id INTEGER,
    actor_user_id INTEGER,
    action TEXT NOT NULL,
    entity_type TEXT,
    entity_id TEXT,
    details TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_saas_audit_tenant ON saas_audit_logs(tenant_id, id);
CREATE TABLE IF NOT EXISTS saas_onboarding (
    tenant_id INTEGER PRIMARY KEY,
    step TEXT NOT NULL DEFAULT 'welcome',
    source_id INTEGER,
    target_id INTEGER,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_channel_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    role TEXT NOT NULL,
    ok INTEGER NOT NULL,
    detail TEXT,
    checked_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS saas_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS saas_channels (
    tenant_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    title TEXT,
    kind TEXT NOT NULL DEFAULT 'channel',
    origin TEXT NOT NULL DEFAULT 'invite',
    added_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, chat_id)
);
"""

# Mongo collections with their key fields (documents mirror the SQL columns).
SAAS_COLLECTIONS = ("saas_tenants", "saas_users", "saas_memberships", "saas_plans",
                    "saas_subscriptions", "saas_audit_logs", "saas_onboarding",
                    "saas_channel_checks", "saas_meta", "saas_channels")


def init_saas_schema():
    """Create the SaaS tables/indexes on whichever backend is active.
    Idempotent, additive only — never touches engine tables."""
    if _db.is_mongo_active:
        mdb = _db.mongo_db
        mdb.saas_tenants.create_index("id", unique=True)
        mdb.saas_users.create_index("telegram_id", unique=True)
        mdb.saas_memberships.create_index([("user_id", 1), ("tenant_id", 1)], unique=True)
        mdb.saas_plans.create_index("name", unique=True)
        mdb.saas_plans.create_index("id", unique=True)
        mdb.saas_subscriptions.create_index([("tenant_id", 1), ("id", 1)])
        mdb.saas_subscriptions.create_index("id", unique=True)
        mdb.saas_audit_logs.create_index([("tenant_id", 1), ("id", 1)])
        mdb.saas_audit_logs.create_index("id", unique=True)
        mdb.saas_onboarding.create_index("tenant_id", unique=True)
        mdb.saas_channel_checks.create_index([("tenant_id", 1), ("chat_id", 1)])
        mdb.saas_meta.create_index("key", unique=True)
        mdb.saas_channels.create_index([("tenant_id", 1), ("chat_id", 1)], unique=True)
        return
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        conn.executescript(SAAS_TABLES_SQL)
        conn.commit()
    finally:
        conn.close()


# ─── meta / bootstrap ──────────────────────────────────────────────────────

def get_meta(key, default=None):
    if _db.is_mongo_active:
        try:
            doc = _db.mongo_db.saas_meta.find_one({"key": key})
            return doc["value"] if doc else default
        except Exception:
            return default
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        row = conn.execute("SELECT value FROM saas_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default
    except sqlite3.OperationalError:
        return default            # SaaS schema not created yet → legacy mode
    finally:
        conn.close()


def set_meta(key, value):
    if _db.is_mongo_active:
        _db.mongo_db.saas_meta.update_one({"key": key}, {"$set": {"value": str(value)}}, upsert=True)
        return True
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        conn.execute("""INSERT INTO saas_meta (key, value) VALUES (?, ?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                     (key, str(value)))
        conn.commit()
        return True
    finally:
        conn.close()


def is_bootstrapped() -> bool:
    return get_meta("bootstrapped") == "1"


def owner_tenant_id():
    """Tenant id of the platform owner's own tenant (None in legacy mode)."""
    val = get_meta("owner_tenant")
    return int(val) if val else None


def _map_legacy_rows_to_tenant(tenant_id: int):
    """Assign pre-SaaS rows (tenant 0 / NULL) to the owner tenant. Idempotent."""
    if _db.is_mongo_active:
        mdb = _db.mongo_db
        for col in ("forwards", "chat_settings", "regex_rules", "history_jobs"):
            mdb[col].update_many({"tenant_id": {"$in": [None, 0]}},
                                 {"$set": {"tenant_id": int(tenant_id)}}, upsert=False)
        mdb.forwards.update_many({"tenant_id": {"$exists": False}},
                                 {"$set": {"tenant_id": int(tenant_id)}})
    else:
        conn = sqlite3.connect(_db.DB_PATH, timeout=10)
        try:
            for tbl in ("forwards", "chat_settings", "regex_rules", "history_jobs"):
                cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})")}
                if "tenant_id" not in cols:
                    continue
                conn.execute(f"UPDATE {tbl} SET tenant_id=? WHERE tenant_id IS NULL OR tenant_id=0",
                             (int(tenant_id),))
            conn.commit()
        finally:
            conn.close()


def bootstrap(owner_telegram_id=None, owner_name="TeleFlow Owner"):
    """One-time SaaS initialization: owner tenant + owner user + default plans.
    Idempotent — safe on every start. Returns the owner tenant id."""
    init_saas_schema()
    if is_bootstrapped():
        return owner_tenant_id()

    now = _now()
    tenant_id = create_tenant(owner_name + " (platform)", status=TENANT_ACTIVE)
    ensure_default_plans()
    try:                                        # paid plan catalog (idempotent)
        from saas.plan_catalog import ensure_catalog_plans
        ensure_catalog_plans()
    except Exception as e:
        logger.warning(f"Plan catalog seeding skipped: {e}")
    if owner_telegram_id:
        upsert_user(int(owner_telegram_id), role=ROLE_OWNER, status=USER_ACTIVE)
        add_membership(int(owner_telegram_id), tenant_id, role="admin")
        # Historic platform staff (super users) keep owner-tenant access.
        try:
            for uid in _db.get_super_users():
                upsert_user(int(uid), role=ROLE_CUSTOMER, status=USER_ACTIVE)
                add_membership(int(uid), tenant_id, role="admin")
        except Exception as e:
            logger.warning(f"Could not map legacy super users to the owner tenant: {e}")

    # Give the owner tenant an everlasting internal subscription.
    plan = get_plan_by_name("Internal") or create_plan("Internal", max_routes=10 ** 6, active=True)
    create_subscription(tenant_id, plan["id"], status=SUB_ACTIVE,
                        period_start=now, period_end=None)
    _map_legacy_rows_to_tenant(tenant_id)
    set_meta("bootstrapped", "1")
    set_meta("owner_tenant", tenant_id)
    audit(tenant_id=tenant_id, actor_user_id=owner_telegram_id, action="saas.bootstrap",
          details="SaaS layer bootstrapped; legacy rows mapped to the owner tenant")
    logger.info(f"SaaS layer bootstrapped (owner tenant #{tenant_id}).")
    return tenant_id


# ─── tenants ───────────────────────────────────────────────────────────────

def create_tenant(name, status=TENANT_ACTIVE, notes=None) -> int:
    now = _now()
    if _db.is_mongo_active:
        from database.extensions import _next_mongo_id
        tid = _next_mongo_id("saas_tenants")
        _db.mongo_db.saas_tenants.insert_one(
            {"id": tid, "name": str(name), "status": status, "created_at": now, "notes": notes})
        return tid
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        cur = conn.execute(
            "INSERT INTO saas_tenants (name, status, created_at, notes) VALUES (?,?,?,?)",
            (str(name), status, now, notes))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def get_tenant(tenant_id):
    if _db.is_mongo_active:
        return _db.mongo_db.saas_tenants.find_one({"id": int(tenant_id)}, {"_id": 0})
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        row = conn.execute("SELECT id, name, status, created_at, notes FROM saas_tenants WHERE id=?",
                           (int(tenant_id),)).fetchone()
        return dict(zip(("id", "name", "status", "created_at", "notes"), row)) if row else None
    finally:
        conn.close()


def update_tenant(tenant_id, **fields):
    allowed = {k: v for k, v in fields.items() if k in ("name", "status", "notes")}
    if not allowed:
        return False
    if _db.is_mongo_active:
        return _db.mongo_db.saas_tenants.update_one({"id": int(tenant_id)}, {"$set": allowed}).matched_count > 0
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        cur = conn.execute("UPDATE saas_tenants SET " + ", ".join(f"{k}=?" for k in allowed)
                           + " WHERE id=?", (*allowed.values(), int(tenant_id)))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_tenants(limit=500):
    if _db.is_mongo_active:
        return list(_db.mongo_db.saas_tenants.find({}, {"_id": 0}).sort("id", 1).limit(limit))
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        rows = conn.execute("SELECT id, name, status, created_at, notes FROM saas_tenants "
                            "ORDER BY id LIMIT ?", (limit,)).fetchall()
        return [dict(zip(("id", "name", "status", "created_at", "notes"), r)) for r in rows]
    finally:
        conn.close()


# ─── users & memberships ───────────────────────────────────────────────────

def upsert_user(telegram_id, username=None, first_name=None, role=ROLE_CUSTOMER,
                status=USER_ACTIVE):
    telegram_id = int(telegram_id)
    now = _now()
    if _db.is_mongo_active:
        doc = {"username": username, "first_name": first_name, "role": role,
               "status": status, "last_seen_at": now}
        _db.mongo_db.saas_users.update_one(
            {"telegram_id": telegram_id},
            {"$set": doc, "$setOnInsert": {"created_at": now}}, upsert=True)
        return get_user(telegram_id)
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        conn.execute("""INSERT INTO saas_users
                        (telegram_id, username, first_name, role, status, created_at, last_seen_at)
                        VALUES (?,?,?,?,?,?,?)
                        ON CONFLICT(telegram_id) DO UPDATE SET
                          username=COALESCE(excluded.username, username),
                          first_name=COALESCE(excluded.first_name, first_name),
                          role=excluded.role, status=excluded.status,
                          last_seen_at=excluded.last_seen_at""",
                     (telegram_id, username, first_name, role, status, now, now))
        conn.commit()
    finally:
        conn.close()
    return get_user(telegram_id)


def get_user(telegram_id):
    if _db.is_mongo_active:
        return _db.mongo_db.saas_users.find_one({"telegram_id": int(telegram_id)}, {"_id": 0})
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        row = conn.execute("""SELECT telegram_id, username, first_name, role, status,
                                      created_at, last_seen_at
                               FROM saas_users WHERE telegram_id=?""", (int(telegram_id),)).fetchone()
        keys = ("telegram_id", "username", "first_name", "role", "status", "created_at", "last_seen_at")
        return dict(zip(keys, row)) if row else None
    finally:
        conn.close()


def touch_user(telegram_id, username=None, first_name=None):
    """Update last_seen (and display name) without changing role/status."""
    telegram_id = int(telegram_id)
    if _db.is_mongo_active:
        sets = {"last_seen_at": _now()}
        if username:
            sets["username"] = username
        if first_name:
            sets["first_name"] = first_name
        _db.mongo_db.saas_users.update_one({"telegram_id": telegram_id}, {"$set": sets})
        return True
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        conn.execute("""UPDATE saas_users SET last_seen_at=?,
                          username=COALESCE(?, username), first_name=COALESCE(?, first_name)
                        WHERE telegram_id=?""", (_now(), username, first_name, telegram_id))
        conn.commit()
        return True
    finally:
        conn.close()


def update_user_status(telegram_id, status):
    if _db.is_mongo_active:
        return _db.mongo_db.saas_users.update_one(
            {"telegram_id": int(telegram_id)}, {"$set": {"status": status}}).matched_count > 0
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        cur = conn.execute("UPDATE saas_users SET status=? WHERE telegram_id=?", (status, int(telegram_id)))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def add_membership(user_id, tenant_id, role="admin") -> bool:
    if get_membership(user_id, tenant_id):
        return True
    now = _now()
    if _db.is_mongo_active:
        _db.mongo_db.saas_memberships.insert_one(
            {"user_id": int(user_id), "tenant_id": int(tenant_id), "role": role, "created_at": now})
        return True
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        conn.execute("INSERT OR IGNORE INTO saas_memberships (user_id, tenant_id, role, created_at) "
                     "VALUES (?,?,?,?)", (int(user_id), int(tenant_id), role, now))
        conn.commit()
        return True
    finally:
        conn.close()


def remove_membership(user_id, tenant_id) -> bool:
    if _db.is_mongo_active:
        return _db.mongo_db.saas_memberships.delete_one(
            {"user_id": int(user_id), "tenant_id": int(tenant_id)}).deleted_count > 0
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        cur = conn.execute("DELETE FROM saas_memberships WHERE user_id=? AND tenant_id=?",
                           (int(user_id), int(tenant_id)))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def get_membership(user_id, tenant_id):
    if _db.is_mongo_active:
        return _db.mongo_db.saas_memberships.find_one(
            {"user_id": int(user_id), "tenant_id": int(tenant_id)}, {"_id": 0})
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        row = conn.execute("SELECT user_id, tenant_id, role, created_at FROM saas_memberships "
                           "WHERE user_id=? AND tenant_id=?", (int(user_id), int(tenant_id))).fetchone()
        return dict(zip(("user_id", "tenant_id", "role", "created_at"), row)) if row else None
    finally:
        conn.close()


def memberships_of_user(user_id):
    if _db.is_mongo_active:
        return list(_db.mongo_db.saas_memberships.find({"user_id": int(user_id)}, {"_id": 0}))
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        rows = conn.execute("SELECT user_id, tenant_id, role, created_at FROM saas_memberships "
                            "WHERE user_id=? ORDER BY tenant_id", (int(user_id),)).fetchall()
        return [dict(zip(("user_id", "tenant_id", "role", "created_at"), r)) for r in rows]
    finally:
        conn.close()


def members_of_tenant(tenant_id):
    if _db.is_mongo_active:
        return list(_db.mongo_db.saas_memberships.find({"tenant_id": int(tenant_id)}, {"_id": 0}))
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        rows = conn.execute("SELECT user_id, tenant_id, role, created_at FROM saas_memberships "
                            "WHERE tenant_id=? ORDER BY user_id", (int(tenant_id),)).fetchall()
        return [dict(zip(("user_id", "tenant_id", "role", "created_at"), r)) for r in rows]
    finally:
        conn.close()


# ─── plans ─────────────────────────────────────────────────────────────────

def ensure_default_plans():
    if not get_plan_by_name("Internal"):
        create_plan("Internal", max_routes=10 ** 6, active=True)
    if not get_plan_by_name(_default_plan_name()):
        create_plan(_default_plan_name(), max_routes=_default_max_routes(), active=True)


def _default_plan_name():
    import config
    return getattr(config, "SAAS_DEFAULT_PLAN", "Starter")


def _default_max_routes():
    import config
    try:
        return int(getattr(config, "SAAS_DEFAULT_MAX_ROUTES", 3))
    except Exception:
        return 3


def create_plan(name, max_routes=3, trial_days=0, price_note=None, active=True):
    now = _now()
    if _db.is_mongo_active:
        from database.extensions import _next_mongo_id
        pid = _next_mongo_id("saas_plans")
        _db.mongo_db.saas_plans.insert_one(
            {"id": pid, "name": name, "max_routes": int(max_routes), "trial_days": int(trial_days),
             "price_note": price_note, "is_active": 1 if active else 0, "created_at": now})
        return get_plan(pid)
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        conn.execute("""INSERT INTO saas_plans (name, max_routes, trial_days, price_note, is_active, created_at)
                        VALUES (?,?,?,?,?,?)""",
                     (name, int(max_routes), int(trial_days), price_note, 1 if active else 0, now))
        conn.commit()
    finally:
        conn.close()
    return get_plan_by_name(name)


def get_plan(plan_id):
    if _db.is_mongo_active:
        return _db.mongo_db.saas_plans.find_one({"id": int(plan_id)}, {"_id": 0})
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        row = conn.execute("""SELECT id, name, max_routes, trial_days, price_note, is_active, created_at
                              FROM saas_plans WHERE id=?""", (int(plan_id),)).fetchone()
        keys = ("id", "name", "max_routes", "trial_days", "price_note", "is_active", "created_at")
        return dict(zip(keys, row)) if row else None
    finally:
        conn.close()


def get_plan_by_name(name):
    if _db.is_mongo_active:
        return _db.mongo_db.saas_plans.find_one({"name": name}, {"_id": 0})
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        row = conn.execute("""SELECT id, name, max_routes, trial_days, price_note, is_active, created_at
                              FROM saas_plans WHERE name=?""", (name,)).fetchone()
        keys = ("id", "name", "max_routes", "trial_days", "price_note", "is_active", "created_at")
        return dict(zip(keys, row)) if row else None
    finally:
        conn.close()


def list_plans(active_only=True):
    if _db.is_mongo_active:
        q = {"is_active": 1} if active_only else {}
        return list(_db.mongo_db.saas_plans.find(q, {"_id": 0}).sort("id", 1))
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        sql = """SELECT id, name, max_routes, trial_days, price_note, is_active, created_at
                 FROM saas_plans"""
        if active_only:
            sql += " WHERE is_active=1"
        rows = conn.execute(sql + " ORDER BY id").fetchall()
        keys = ("id", "name", "max_routes", "trial_days", "price_note", "is_active", "created_at")
        return [dict(zip(keys, r)) for r in rows]
    finally:
        conn.close()


def update_plan(plan_id, **fields):
    """Update an editable plan column (max_routes / trial_days / price_note /
    is_active). Used by the plan catalog sync — plan ids and subscriptions
    referencing them are never touched."""
    allowed = {k: v for k, v in fields.items()
               if k in ("max_routes", "trial_days", "price_note", "is_active")}
    if not allowed:
        return False
    if _db.is_mongo_active:
        return _db.mongo_db.saas_plans.update_one(
            {"id": int(plan_id)}, {"$set": allowed}).matched_count > 0
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        cur = conn.execute("UPDATE saas_plans SET " + ", ".join(f"{k}=?" for k in allowed)
                           + " WHERE id=?", (*allowed.values(), int(plan_id)))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# ─── subscriptions ─────────────────────────────────────────────────────────

def create_subscription(tenant_id, plan_id, status=SUB_ACTIVE, period_start=None,
                        period_end=None):
    now = _now()
    if _db.is_mongo_active:
        from database.extensions import _next_mongo_id
        sid = _next_mongo_id("saas_subscriptions")
        _db.mongo_db.saas_subscriptions.insert_one(
            {"id": sid, "tenant_id": int(tenant_id), "plan_id": int(plan_id), "status": status,
             "current_period_start": period_start or now, "current_period_end": period_end,
             "cancelled_at": None, "updated_at": now, "created_at": now})
        return sid
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        cur = conn.execute(
            """INSERT INTO saas_subscriptions
               (tenant_id, plan_id, status, current_period_start, current_period_end,
                cancelled_at, updated_at, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (int(tenant_id), int(plan_id), status, period_start or now, period_end, None, now, now))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def get_active_subscription(tenant_id):
    """The tenant's currently effective subscription (trial/active), latest first."""
    if _db.is_mongo_active:
        doc = _db.mongo_db.saas_subscriptions.find_one(
            {"tenant_id": int(tenant_id), "status": {"$in": [SUB_TRIAL, SUB_ACTIVE]}},
            sort=[("id", -1)])
        return doc
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        row = conn.execute("""SELECT id, tenant_id, plan_id, status, current_period_start,
                                     current_period_end, cancelled_at, updated_at, created_at
                              FROM saas_subscriptions
                              WHERE tenant_id=? AND status IN (?,?)
                              ORDER BY id DESC LIMIT 1""",
                           (int(tenant_id), SUB_TRIAL, SUB_ACTIVE)).fetchone()
        keys = ("id", "tenant_id", "plan_id", "status", "current_period_start",
                "current_period_end", "cancelled_at", "updated_at", "created_at")
        return dict(zip(keys, row)) if row else None
    finally:
        conn.close()


def latest_subscription(tenant_id):
    """Most recent subscription row of any status (owner console view)."""
    if _db.is_mongo_active:
        return _db.mongo_db.saas_subscriptions.find_one(
            {"tenant_id": int(tenant_id)}, sort=[("id", -1)])
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        row = conn.execute("""SELECT id, tenant_id, plan_id, status, current_period_start,
                                     current_period_end, cancelled_at, updated_at, created_at
                              FROM saas_subscriptions WHERE tenant_id=?
                              ORDER BY id DESC LIMIT 1""", (int(tenant_id),)).fetchone()
        keys = ("id", "tenant_id", "plan_id", "status", "current_period_start",
                "current_period_end", "cancelled_at", "updated_at", "created_at")
        return dict(zip(keys, row)) if row else None
    finally:
        conn.close()


def update_subscription(subscription_id, **fields):
    allowed = {k: v for k, v in fields.items()
               if k in ("status", "current_period_start", "current_period_end",
                        "cancelled_at", "plan_id")}
    if not allowed:
        return False
    allowed["updated_at"] = _now()
    if _db.is_mongo_active:
        return _db.mongo_db.saas_subscriptions.update_one(
            {"id": int(subscription_id)}, {"$set": allowed}).matched_count > 0
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        cur = conn.execute("UPDATE saas_subscriptions SET " + ", ".join(f"{k}=?" for k in allowed)
                           + " WHERE id=?", (*allowed.values(), int(subscription_id)))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def subscriptions_due_for_expiry(now=None):
    """Active/trial subscriptions whose period ended (candidates for expiry)."""
    now = now or _now()
    if _db.is_mongo_active:
        cur = _db.mongo_db.saas_subscriptions.find({
            "status": {"$in": [SUB_TRIAL, SUB_ACTIVE]},
            "current_period_end": {"$ne": None, "$lte": now},
        })
        return list(cur)
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        rows = conn.execute("""SELECT id, tenant_id, plan_id, status, current_period_start,
                                      current_period_end, cancelled_at, updated_at, created_at
                               FROM saas_subscriptions
                               WHERE status IN (?,?) AND current_period_end IS NOT NULL
                                 AND current_period_end <= ?""",
                            (SUB_TRIAL, SUB_ACTIVE, now)).fetchall()
        keys = ("id", "tenant_id", "plan_id", "status", "current_period_start",
                "current_period_end", "cancelled_at", "updated_at", "created_at")
        return [dict(zip(keys, r)) for r in rows]
    finally:
        conn.close()


# ─── audit log ─────────────────────────────────────────────────────────────

def audit(tenant_id, actor_user_id, action, entity_type=None, entity_id=None, details=None):
    """Append-only audit trail. Never raises into the caller's flow."""
    try:
        row = {"tenant_id": tenant_id, "actor_user_id": actor_user_id, "action": str(action),
               "entity_type": entity_type, "entity_id": None if entity_id is None else str(entity_id),
               "details": details if details is None or isinstance(details, str)
                          else json.dumps(details, ensure_ascii=False, default=str),
               "created_at": _now()}
        if _db.is_mongo_active:
            from database.extensions import _next_mongo_id
            row["id"] = _next_mongo_id("saas_audit_logs")
            _db.mongo_db.saas_audit_logs.insert_one(row)
            return row["id"]
        conn = sqlite3.connect(_db.DB_PATH, timeout=10)
        try:
            cur = conn.execute(
                """INSERT INTO saas_audit_logs
                   (tenant_id, actor_user_id, action, entity_type, entity_id, details, created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (row["tenant_id"], row["actor_user_id"], row["action"], row["entity_type"],
                 row["entity_id"], row["details"], row["created_at"]))
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()
    except Exception as e:
        logger.error(f"Audit write failed ({action}): {e}")
        return None


def get_audit_logs(tenant_id=None, limit=30):
    """Tenant-scoped when tenant_id given; full trail only for the owner console."""
    if _db.is_mongo_active:
        q = {} if tenant_id is None else {"tenant_id": int(tenant_id)}
        return list(_db.mongo_db.saas_audit_logs.find(q, {"_id": 0}).sort("id", -1).limit(limit))
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        keys = ("id", "tenant_id", "actor_user_id", "action", "entity_type", "entity_id",
                "details", "created_at")
        if tenant_id is None:
            rows = conn.execute(f"SELECT {', '.join(keys)} FROM saas_audit_logs "
                                f"ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        else:
            rows = conn.execute(f"SELECT {', '.join(keys)} FROM saas_audit_logs "
                                f"WHERE tenant_id=? ORDER BY id DESC LIMIT ?",
                                (int(tenant_id), limit)).fetchall()
        return [dict(zip(keys, r)) for r in rows]
    finally:
        conn.close()


# ─── onboarding records ────────────────────────────────────────────────────

ONBOARDING_STEPS = ("welcome", "add_account", "provide_channels", "validate", "configure", "done")


def get_onboarding(tenant_id):
    if _db.is_mongo_active:
        return _db.mongo_db.saas_onboarding.find_one({"tenant_id": int(tenant_id)}, {"_id": 0})
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        row = conn.execute("SELECT tenant_id, step, source_id, target_id, updated_at "
                           "FROM saas_onboarding WHERE tenant_id=?", (int(tenant_id),)).fetchone()
        keys = ("tenant_id", "step", "source_id", "target_id", "updated_at")
        return dict(zip(keys, row)) if row else None
    finally:
        conn.close()


def set_onboarding(tenant_id, step, source_id=None, target_id=None):
    now = _now()
    if _db.is_mongo_active:
        _db.mongo_db.saas_onboarding.update_one(
            {"tenant_id": int(tenant_id)},
            {"$set": {"step": step, "source_id": source_id, "target_id": target_id,
                      "updated_at": now}}, upsert=True)
        return True
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        conn.execute("""INSERT INTO saas_onboarding (tenant_id, step, source_id, target_id, updated_at)
                        VALUES (?,?,?,?,?)
                        ON CONFLICT(tenant_id) DO UPDATE SET
                          step=excluded.step, source_id=excluded.source_id,
                          target_id=excluded.target_id, updated_at=excluded.updated_at""",
                     (int(tenant_id), step, source_id, target_id, now))
        conn.commit()
        return True
    finally:
        conn.close()


# ─── channel permission checks (validation log) ────────────────────────────

def record_channel_check(tenant_id, chat_id, role, ok, detail=None):
    now = _now()
    if _db.is_mongo_active:
        from database.extensions import _next_mongo_id
        cid = _next_mongo_id("saas_channel_checks")
        _db.mongo_db.saas_channel_checks.insert_one(
            {"id": cid, "tenant_id": int(tenant_id), "chat_id": int(chat_id), "role": role,
             "ok": 1 if ok else 0, "detail": detail, "checked_at": now})
        return cid
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        cur = conn.execute(
            """INSERT INTO saas_channel_checks (tenant_id, chat_id, role, ok, detail, checked_at)
               VALUES (?,?,?,?,?,?)""",
            (int(tenant_id), int(chat_id), role, 1 if ok else 0, detail, now))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def latest_channel_checks(tenant_id, limit=20):
    if _db.is_mongo_active:
        return list(_db.mongo_db.saas_channel_checks.find(
            {"tenant_id": int(tenant_id)}, {"_id": 0}).sort("id", -1).limit(limit))
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        keys = ("id", "tenant_id", "chat_id", "role", "ok", "detail", "checked_at")
        rows = conn.execute(f"SELECT {', '.join(keys)} FROM saas_channel_checks "
                            f"WHERE tenant_id=? ORDER BY id DESC LIMIT ?",
                            (int(tenant_id), limit)).fetchall()
        return [dict(zip(keys, r)) for r in rows]
    finally:
        conn.close()


# ─── connected channels (tenant-scoped registry) ───────────────────────────

def add_channel(tenant_id, chat_id, title=None, kind="channel", origin="invite") -> bool:
    """Remember a channel the shared account joined / is a member of, for one
    tenant. Upsert: re-connecting refreshes title/kind/origin."""
    now = _now()
    if _db.is_mongo_active:
        _db.mongo_db.saas_channels.update_one(
            {"tenant_id": int(tenant_id), "chat_id": int(chat_id)},
            {"$set": {"title": title, "kind": kind, "origin": origin, "added_at": now}},
            upsert=True)
        return True
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        conn.execute("""INSERT INTO saas_channels (tenant_id, chat_id, title, kind, origin, added_at)
                        VALUES (?,?,?,?,?,?)
                        ON CONFLICT(tenant_id, chat_id) DO UPDATE SET
                          title=excluded.title, kind=excluded.kind, origin=excluded.origin,
                          added_at=excluded.added_at""",
                     (int(tenant_id), int(chat_id), title, kind, origin, now))
        conn.commit()
        return True
    finally:
        conn.close()


def list_channels(tenant_id):
    """The tenant's connected channels (never another tenant's)."""
    if _db.is_mongo_active:
        return list(_db.mongo_db.saas_channels.find({"tenant_id": int(tenant_id)}, {"_id": 0})
                    .sort("added_at", 1))
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        keys = ("tenant_id", "chat_id", "title", "kind", "origin", "added_at")
        rows = conn.execute(f"SELECT {', '.join(keys)} FROM saas_channels WHERE tenant_id=? "
                            f"ORDER BY added_at, chat_id", (int(tenant_id),)).fetchall()
        return [dict(zip(keys, r)) for r in rows]
    finally:
        conn.close()


def get_channel(tenant_id, chat_id):
    if _db.is_mongo_active:
        return _db.mongo_db.saas_channels.find_one(
            {"tenant_id": int(tenant_id), "chat_id": int(chat_id)}, {"_id": 0})
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        keys = ("tenant_id", "chat_id", "title", "kind", "origin", "added_at")
        row = conn.execute(f"SELECT {', '.join(keys)} FROM saas_channels "
                           f"WHERE tenant_id=? AND chat_id=?",
                           (int(tenant_id), int(chat_id))).fetchone()
        return dict(zip(keys, row)) if row else None
    finally:
        conn.close()


def remove_channel(tenant_id, chat_id) -> bool:
    """Forget a channel for one tenant (scoped: another tenant's entry is
    never touched). This does not make the shared account leave the channel."""
    if _db.is_mongo_active:
        return _db.mongo_db.saas_channels.delete_one(
            {"tenant_id": int(tenant_id), "chat_id": int(chat_id)}).deleted_count > 0
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        cur = conn.execute("DELETE FROM saas_channels WHERE tenant_id=? AND chat_id=?",
                           (int(tenant_id), int(chat_id)))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# ─── backup / restore support ──────────────────────────────────────────────

def export_saas_collections() -> dict:
    """Every SaaS collection as plain dicts (operator backup)."""
    out = {}
    if _db.is_mongo_active:
        for col in SAAS_COLLECTIONS:
            out[col] = [{k: v for k, v in d.items() if k != "_id"}
                        for d in _db.mongo_db[col].find({})]
        return out
    conn = sqlite3.connect(_db.DB_PATH, timeout=10)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'saas_%'")]
        for t in tables:
            cur = conn.execute(f"SELECT * FROM {t}")
            keys = [d[0] for d in cur.description]
            out[t] = [dict(zip(keys, row)) for row in cur.fetchall()]
        return out
    finally:
        conn.close()


def restore_saas_collections(backup: dict) -> dict:
    """Restore SaaS collections from a backup dict. Collections absent from the
    backup are left untouched."""
    report = {}
    for col in SAAS_COLLECTIONS:
        rows = backup.get(col)
        if rows is None:
            continue
        if _db.is_mongo_active:
            _db.mongo_db[col].delete_many({})
            if rows:
                _db.mongo_db[col].insert_many([{k: v for k, v in r.items() if k != "_id"} for r in rows])
        else:
            conn = sqlite3.connect(_db.DB_PATH, timeout=10)
            try:
                cur = conn.execute(f"SELECT * FROM {col}")
                cols = [d[0] for d in cur.description]
                conn.execute(f"DELETE FROM {col}")
                for r in rows:
                    if not isinstance(r, dict):
                        raise ValueError(f"invalid row in backup collection '{col}'")
                    conn.execute(f"INSERT OR REPLACE INTO {col} ({', '.join(cols)}) "
                                 f"VALUES ({', '.join('?' * len(cols))})",
                                 tuple(r.get(c) for c in cols))
                conn.commit()
            finally:
                conn.close()
        report[col] = len(rows)
    return report
