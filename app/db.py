import json
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

DB_PATH = Path(__file__).parent.parent / "data" / "swiftqueue.db"

# These area URLs were group-picker pages with no clinics on them, so subscribers never
# got any slots. Each moves to its adult / GP-referral group. Idempotent; safe to rerun.
_SQ = "https://www.swiftqueue.co.uk"
_MOVED_AREA_URLS: dict[str, str] = {
    f"{_SQ}/lewisham.php": f"{_SQ}/lewisham.php?group=LEWISH",
    f"{_SQ}/medway.php": f"{_SQ}/medway.php?group=Medway_Adult",
    f"{_SQ}/NUH_Phlebotomy.php": f"{_SQ}/NUH_Phlebotomy.php?group=NUHABT",
    f"{_SQ}/royal_berkshire.php": f"{_SQ}/royal_berkshire.php?group=RBNHSFT",
    f"{_SQ}/UCLH_CC.php": f"{_SQ}/UCLH_CC.php?group=UCLHGP",
}


def parse_clinics(value: str | None) -> set[str] | None:
    """Return the set of allowed clinic names, or None if unrestricted (all clinics)."""
    return set(json.loads(value)) if value else None


@contextmanager
def get_db() -> Generator[sqlite3.Connection, None, None]:
    DB_PATH.parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _add_chat_id_to_telegram_messages_key(conn: sqlite3.Connection) -> None:
    """Rebuild telegram_messages so its UNIQUE key includes chat_id.

    The old key (token, area_url, slot_date, slot_time, clinic) let only the first linked
    chat's message be stored, so other chats on the same subscription never had their
    alerts edited to "gone". Idempotent: skips once the key already has chat_id.
    """
    table_sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='telegram_messages'"
    ).fetchone()[0]
    if "UNIQUE (token, area_url," not in table_sql:
        return
    conn.executescript("""
        ALTER TABLE telegram_messages RENAME TO telegram_messages_old;
        CREATE TABLE telegram_messages (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            token      TEXT NOT NULL,
            chat_id    TEXT NOT NULL,
            message_id INTEGER NOT NULL,
            area_url   TEXT NOT NULL,
            slot_date  DATE NOT NULL,
            slot_time  TEXT NOT NULL,
            clinic     TEXT NOT NULL,
            UNIQUE (token, chat_id, area_url, slot_date, slot_time, clinic)
        );
        INSERT INTO telegram_messages
            (id, token, chat_id, message_id, area_url, slot_date, slot_time, clinic)
            SELECT id, token, chat_id, message_id, area_url, slot_date, slot_time, clinic
            FROM telegram_messages_old;
        DROP TABLE telegram_messages_old;
    """)


def init_db() -> None:
    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                token             TEXT UNIQUE NOT NULL,
                area_url          TEXT NOT NULL,
                target_date       DATE NOT NULL,
                push_subscription TEXT,
                telegram_chat_id  TEXT,
                created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                active            INTEGER DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS telegram_subscribers (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                token     TEXT NOT NULL,
                chat_id   TEXT NOT NULL,
                linked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (token, chat_id)
            );

            CREATE TABLE IF NOT EXISTS telegram_messages (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                token      TEXT NOT NULL,
                chat_id    TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                area_url   TEXT NOT NULL,
                slot_date  DATE NOT NULL,
                slot_time  TEXT NOT NULL,
                clinic     TEXT NOT NULL,
                UNIQUE (token, chat_id, area_url, slot_date, slot_time, clinic)
            );

            CREATE TABLE IF NOT EXISTS area_meta (
                url            TEXT PRIMARY KEY,
                last_scraped_at TEXT
            );

            CREATE TABLE IF NOT EXISTS active_slots (
                url           TEXT NOT NULL,
                slot_date     DATE NOT NULL,
                slot_time     TEXT NOT NULL,
                clinic        TEXT NOT NULL,
                booking_url   TEXT DEFAULT '',
                first_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                seen_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (url, slot_date, slot_time, clinic)
            );
        """)
        for migration in [
            "ALTER TABLE active_slots ADD COLUMN booking_url TEXT DEFAULT ''",
            "ALTER TABLE users ADD COLUMN push_subscription TEXT",
            "ALTER TABLE users ADD COLUMN clinics TEXT",
            "ALTER TABLE area_meta ADD COLUMN last_attempt_at TEXT",
            "ALTER TABLE area_meta ADD COLUMN last_error TEXT",
            "ALTER TABLE area_meta ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE area_meta ADD COLUMN last_duration_ms INTEGER",
        ]:
            try:
                conn.execute(migration)
            except sqlite3.OperationalError:
                pass  # column already exists
        _add_chat_id_to_telegram_messages_key(conn)
        for old_url, new_url in _MOVED_AREA_URLS.items():
            conn.execute(
                "UPDATE users SET area_url=? WHERE area_url=?", (new_url, old_url)
            )
