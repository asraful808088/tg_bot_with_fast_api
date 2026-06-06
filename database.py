import aiosqlite, uuid, os
from datetime import datetime
from pathlib import Path
from cryptography.fernet import Fernet

DB_PATH = Path("data/bot.db")

# ========== ENCRYPTION KEY ==========
# Move this to .env in production!
ENCRYPTION_KEY = b'axgV_x0gJDKtzi33Sakcug8rVQ2Lf2a9HD_5yOoxVK8='
cipher = Fernet(ENCRYPTION_KEY)


async def init_db():
    """Initialize all database tables"""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id                TEXT PRIMARY KEY,
                telegram_id       TEXT UNIQUE,
                telegram_username TEXT,
                telegram_name     TEXT,
                joined_at         TEXT,
                last_active       TEXT,
                message_count     INTEGER DEFAULT 0,
                status            TEXT DEFAULT 'active'
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id          TEXT PRIMARY KEY,
                user_id     TEXT,
                platform    TEXT,
                content     TEXT,
                direction   TEXT,
                created_at  TEXT,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS broadcasts (
                id         TEXT PRIMARY KEY,
                content    TEXT,
                sent_count INTEGER DEFAULT 0,
                created_at TEXT
            )
        """)

        # ── KEY CHANGE ──
        # Primary key is now a generated UUID `id`.
        # telegram_id is just an indexed column — allows multiple rows per user.
        # phone_number has a UNIQUE constraint so no phone can be registered twice.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS user_sessions (
                id                       TEXT PRIMARY KEY,
                telegram_id              TEXT NOT NULL,
                phone_number             TEXT NOT NULL UNIQUE,
                session_string_encrypted TEXT NOT NULL,
                created_at               TEXT,
                last_used                TEXT,
                is_active                INTEGER DEFAULT 1
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_sessions_telegram_id
            ON user_sessions(telegram_id)
        """)
        await db.commit()

    # Migrate existing DB if it still has the old single-primary-key schema
    await _migrate_sessions_table()


async def _migrate_sessions_table():
    """
    One-time migration: if user_sessions still uses telegram_id as PRIMARY KEY,
    recreate it with the new schema and copy existing rows over.
    Safe to run on every startup — it no-ops if already migrated.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("PRAGMA table_info(user_sessions)") as cur:
            columns = {row[1]: row for row in await cur.fetchall()}

        # If 'id' column already exists, we're already on the new schema
        if "id" in columns:
            return

        # Old schema detected — migrate
        await db.execute("ALTER TABLE user_sessions RENAME TO user_sessions_old")
        await db.execute("""
            CREATE TABLE user_sessions (
                id                       TEXT PRIMARY KEY,
                telegram_id              TEXT NOT NULL,
                phone_number             TEXT NOT NULL UNIQUE,
                session_string_encrypted TEXT NOT NULL,
                created_at               TEXT,
                last_used                TEXT,
                is_active                INTEGER DEFAULT 1
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_sessions_telegram_id
            ON user_sessions(telegram_id)
        """)
        # Copy existing rows, generating new UUIDs for the id column
        async with db.execute("SELECT * FROM user_sessions_old") as cur:
            rows = await cur.fetchall()
        for row in rows:
            # old columns: telegram_id, phone_number, session_string_encrypted,
            #              created_at, last_used, is_active
            await db.execute("""
                INSERT INTO user_sessions
                    (id, telegram_id, phone_number, session_string_encrypted,
                     created_at, last_used, is_active)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (str(uuid.uuid4()), row[0], row[1], row[2], row[3], row[4], row[5]))
        await db.execute("DROP TABLE user_sessions_old")
        await db.commit()


# ─────────────────────────────────────────────
# User helpers
# ─────────────────────────────────────────────

async def upsert_user(data: dict) -> str:
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT id FROM users WHERE telegram_id=?",
                              (str(data.get("telegram_id", "")),)) as cur:
            row = await cur.fetchone()
        if row:
            uid = row["id"]
            await db.execute(
                "UPDATE users SET telegram_username=?, telegram_name=?, last_active=?, "
                "message_count=message_count+1 WHERE id=?",
                (data.get("telegram_username", ""), data.get("telegram_name", ""), now, uid))
        else:
            uid = str(uuid.uuid4())
            await db.execute(
                "INSERT INTO users(id, telegram_id, telegram_username, telegram_name, joined_at, last_active) "
                "VALUES(?,?,?,?,?,?)",
                (uid, str(data.get("telegram_id", "")), data.get("telegram_username", ""),
                 data.get("telegram_name", ""), now, now))
        await db.commit()
    return uid


async def log_message(user_id: str, platform: str, content: str, direction: str):
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO messages(id, user_id, platform, content, direction, created_at) VALUES(?,?,?,?,?,?)",
            (str(uuid.uuid4()), user_id, platform, content, direction, now))
        await db.commit()


async def get_all_users():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users ORDER BY joined_at DESC") as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_recent_messages(limit=20):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT m.*, u.telegram_name, u.telegram_username FROM messages m "
            "LEFT JOIN users u ON m.user_id=u.id ORDER BY m.created_at DESC LIMIT ?",
            (limit,)) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def save_broadcast(content: str, sent_count: int):
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO broadcasts(id, content, sent_count, created_at) VALUES(?,?,?,?)",
            (str(uuid.uuid4()), content, sent_count, now))
        await db.commit()


# ─────────────────────────────────────────────
# Session management
# ─────────────────────────────────────────────

async def phone_number_exists(phone_number: str) -> bool:
    """
    Returns True if this phone number already has an active session
    belonging to ANY user. Blocks duplicate registrations globally.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT 1 FROM user_sessions WHERE phone_number = ? AND is_active = 1",
            (phone_number,)
        ) as cur:
            return await cur.fetchone() is not None


async def session_exists(telegram_id: str) -> bool:
    """
    Returns True if this telegram_id has at least one active session.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT 1 FROM user_sessions WHERE telegram_id = ? AND is_active = 1",
            (telegram_id,)
        ) as cur:
            return await cur.fetchone() is not None


async def store_user_session(telegram_id: str, phone_number: str, session_string: str):
    """
    Encrypt and INSERT a new session row.
    Each call always adds a new row — existing sessions are never touched.
    (phone_number UNIQUE constraint prevents true duplicates at DB level.)
    """
    encrypted_session = cipher.encrypt(session_string.encode())
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO user_sessions
                (id, telegram_id, phone_number, session_string_encrypted,
                 created_at, last_used, is_active)
            VALUES (?, ?, ?, ?, ?, ?, 1)
        """, (str(uuid.uuid4()), telegram_id, phone_number, encrypted_session, now, now))
        await db.commit()


async def get_user_session(telegram_id: str) -> str | None:
    """Return decrypted session string for the most recent active session, or None."""
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            "SELECT session_string_encrypted FROM user_sessions "
            "WHERE telegram_id = ? AND is_active = 1 "
            "ORDER BY created_at DESC LIMIT 1",
            (telegram_id,)
        ) as cur:
            row = await cur.fetchone()
    if not row:
        return None
    try:
        return cipher.decrypt(row[0]).decode()
    except Exception:
        return None


async def get_user_sessions(telegram_id: str) -> list[dict]:
    """Return all active sessions for a telegram_id (metadata only, no secrets)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, phone_number, created_at, last_used "
            "FROM user_sessions WHERE telegram_id = ? AND is_active = 1 "
            "ORDER BY created_at DESC",
            (telegram_id,)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def revoke_session_by_phone(telegram_id: str, phone_number: str) -> bool:
    """
    Revoke a specific session identified by (telegram_id + phone_number).
    Returns True if a row was actually updated.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE user_sessions SET is_active = 0 "
            "WHERE telegram_id = ? AND phone_number = ? AND is_active = 1",
            (telegram_id, phone_number)
        )
        await db.commit()
        return cur.rowcount > 0


async def revoke_user_session(telegram_id: str):
    """Mark ALL sessions for this telegram_id as inactive."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE user_sessions SET is_active = 0 WHERE telegram_id = ?",
            (telegram_id,))
        await db.commit()


async def get_all_sessions():
    """Get all active sessions (metadata only, no secrets)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""
            SELECT telegram_id, phone_number, created_at, last_used
            FROM user_sessions WHERE is_active = 1
            ORDER BY created_at DESC
        """) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_all_sessions_with_files():
    """Get all sessions (active + inactive) with metadata."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""
            SELECT telegram_id, phone_number, created_at, last_used, is_active
            FROM user_sessions ORDER BY created_at DESC
        """) as cur:
            return [dict(r) for r in await cur.fetchall()]


async def get_stats():
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM users") as cur:
            total_users = (await cur.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM messages") as cur:
            total_msgs = (await cur.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM users WHERE last_active > datetime('now','-1 day')"
        ) as cur:
            active_today = (await cur.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM broadcasts") as cur:
            total_broadcasts = (await cur.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM user_sessions WHERE is_active=1"
        ) as cur:
            active_sessions = (await cur.fetchone())[0]
    return {
        "total_users":       total_users,
        "total_messages":    total_msgs,
        "active_today":      active_today,
        "total_broadcasts":  total_broadcasts,
        "active_sessions":   active_sessions,
    }