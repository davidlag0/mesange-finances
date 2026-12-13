import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

VALID_LOCALE_PREFS = ("auto", "en_CA", "fr_CA")


@contextmanager
def _connect(db_path: Path) -> Generator[sqlite3.Connection]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path, timeout=5.0)
    try:
        with con:
            _ = con.execute("""
                CREATE TABLE IF NOT EXISTS user_preferences (
                    user_id TEXT PRIMARY KEY,
                    locale_pref TEXT NOT NULL DEFAULT 'auto',
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """)
            yield con
    finally:
        con.close()


def get_locale_pref(db_path: Path, user_id: str) -> str:
    with _connect(db_path) as con:
        rows = con.execute(
            "SELECT locale_pref FROM user_preferences WHERE user_id = ?",
            (user_id,),
        ).fetchall()
    for pref in VALID_LOCALE_PREFS:
        if (pref,) in rows:
            return pref
    return "auto"


def set_locale_pref(db_path: Path, user_id: str, locale_pref: str) -> str:
    clean = locale_pref if locale_pref in VALID_LOCALE_PREFS else "auto"
    with _connect(db_path) as con:
        _ = con.execute(
            """
            INSERT INTO user_preferences (user_id, locale_pref, updated_at)
            VALUES (?, ?, datetime('now'))
            ON CONFLICT(user_id) DO UPDATE SET
                locale_pref = excluded.locale_pref,
                updated_at = datetime('now')
            """,
            (user_id, clean),
        )
    return clean
