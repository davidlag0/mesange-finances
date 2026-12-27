import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path

VALID_LOCALE_PREFS = ("auto", "en_CA", "fr_CA")

DEFAULT_GRACE_CYCLES = 1
MAX_GRACE_CYCLES = 12

BUDGET_EXTRA_COLUMNS = {
    "kind": "TEXT NOT NULL DEFAULT 'expense'",
    "baseline_amount": "REAL",
    "baseline_cadence": "TEXT",
    "acked_amount": "REAL",
    "acked_cadence": "TEXT",
}


@dataclass(frozen=True)
class BudgetSeries:
    key: str
    name: str
    kind: str
    status: str  # active | retired | rejected
    baseline_amount: float | None
    baseline_cadence: str | None
    acked_amount: float | None
    acked_cadence: str | None


@dataclass(frozen=True)
class BudgetBreak:
    key: str
    noted_on: str
    old_amount: float | None
    new_amount: float | None
    old_cadence: str | None
    new_cadence: str | None
    note: str


@dataclass(frozen=True)
class BudgetSettings:
    until: date | None  # data is complete up to this date; later rows are ignored
    grace_cycles: int  # a series is "ended" once it is this many cycles late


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
            _ = con.execute("""
                CREATE TABLE IF NOT EXISTS hidden_categories (
                    categorie TEXT PRIMARY KEY
                )
                """)
            _ = con.execute("""
                CREATE TABLE IF NOT EXISTS budget_ignored_categories (
                    categorie TEXT PRIMARY KEY
                )
                """)
            _ = con.execute("""
                CREATE TABLE IF NOT EXISTS budget_options (
                    name TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """)
            _ = con.execute("""
                CREATE TABLE IF NOT EXISTS budget_series (
                    key TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL
                )
                """)
            # Older databases may have the 3-column version of budget_series.
            existing = {
                str(r[1])
                for r in con.execute("PRAGMA table_info(budget_series)").fetchall()
            }
            for column, ddl in BUDGET_EXTRA_COLUMNS.items():
                if column not in existing:
                    _ = con.execute(
                        f"ALTER TABLE budget_series ADD COLUMN {column} {ddl}"  # noqa: S608
                    )
            _ = con.execute("""
                UPDATE budget_series SET key = 'expense:' || key
                WHERE key NOT LIKE 'expense:%' AND key NOT LIKE 'income:%'
                """)
            _ = con.execute("""
                CREATE TABLE IF NOT EXISTS budget_breaks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    key TEXT NOT NULL,
                    noted_on TEXT NOT NULL,
                    old_amount REAL,
                    new_amount REAL,
                    old_cadence TEXT,
                    new_cadence TEXT,
                    note TEXT NOT NULL DEFAULT ''
                )
                """)
            yield con
    finally:
        con.close()


def _opt_float(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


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


def get_hidden_categories(db_path: Path) -> list[str]:
    with _connect(db_path) as con:
        rows: list[tuple[object, ...]] = con.execute(
            "SELECT categorie FROM hidden_categories ORDER BY categorie ASC"
        ).fetchall()
    return [r[0] for r in rows if r and isinstance(r[0], str)]


def set_hidden_categories(db_path: Path, categories: list[str]) -> None:
    clean = sorted({c.strip() for c in categories if c and c.strip()})
    with _connect(db_path) as con:
        _ = con.execute("DELETE FROM hidden_categories")
        _ = con.executemany(
            "INSERT INTO hidden_categories (categorie) VALUES (?)",
            [(c,) for c in clean],
        )


def get_budget_ignored_categories(db_path: Path) -> list[str]:
    with _connect(db_path) as con:
        rows: list[tuple[object, ...]] = con.execute(
            "SELECT categorie FROM budget_ignored_categories ORDER BY categorie ASC"
        ).fetchall()
    return [r[0] for r in rows if r and isinstance(r[0], str)]


def set_budget_ignored_categories(db_path: Path, categories: list[str]) -> None:
    clean = sorted({c.strip() for c in categories if c and c.strip()})
    with _connect(db_path) as con:
        _ = con.execute("DELETE FROM budget_ignored_categories")
        _ = con.executemany(
            "INSERT INTO budget_ignored_categories (categorie) VALUES (?)",
            [(c,) for c in clean],
        )


def get_budget_settings(db_path: Path) -> BudgetSettings:
    with _connect(db_path) as con:
        rows: list[tuple[object, ...]] = con.execute(
            "SELECT name, value FROM budget_options"
        ).fetchall()
    values = {str(r[0]): str(r[1]) for r in rows}

    until: date | None = None
    raw_until = values.get("until", "")
    if raw_until:
        try:
            until = date.fromisoformat(raw_until)
        except ValueError:
            until = None

    try:
        grace = int(values.get("grace_cycles", str(DEFAULT_GRACE_CYCLES)))
    except ValueError:
        grace = DEFAULT_GRACE_CYCLES
    return BudgetSettings(
        until=until, grace_cycles=min(max(grace, 1), MAX_GRACE_CYCLES)
    )


def set_budget_settings(db_path: Path, until: date | None, grace_cycles: int) -> None:
    grace = min(max(grace_cycles, 1), MAX_GRACE_CYCLES)
    with _connect(db_path) as con:
        _ = con.executemany(
            """
            INSERT INTO budget_options (name, value) VALUES (?, ?)
            ON CONFLICT(name) DO UPDATE SET value = excluded.value
            """,
            [
                ("until", until.isoformat() if until is not None else ""),
                ("grace_cycles", str(grace)),
            ],
        )


def get_budget_series(db_path: Path) -> dict[str, BudgetSeries]:
    with _connect(db_path) as con:
        rows: list[tuple[object, ...]] = con.execute("""
            SELECT key, name, kind, status, baseline_amount, baseline_cadence,
                   acked_amount, acked_cadence
            FROM budget_series
            """).fetchall()
    result: dict[str, BudgetSeries] = {}
    for r in rows:
        series = BudgetSeries(
            key=str(r[0]),
            name=str(r[1]),
            kind=str(r[2]),
            status=str(r[3]),
            baseline_amount=_opt_float(r[4]),
            baseline_cadence=_opt_str(r[5]),
            acked_amount=_opt_float(r[6]),
            acked_cadence=_opt_str(r[7]),
        )
        result[series.key] = series
    return result


def upsert_budget_series(db_path: Path, s: BudgetSeries) -> None:
    with _connect(db_path) as con:
        _ = con.execute(
            """
            INSERT INTO budget_series
                (key, name, kind, status, baseline_amount, baseline_cadence,
                 acked_amount, acked_cadence)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                name = excluded.name,
                kind = excluded.kind,
                status = excluded.status,
                baseline_amount = excluded.baseline_amount,
                baseline_cadence = excluded.baseline_cadence,
                acked_amount = excluded.acked_amount,
                acked_cadence = excluded.acked_cadence
            """,
            (
                s.key,
                s.name,
                s.kind,
                s.status,
                s.baseline_amount,
                s.baseline_cadence,
                s.acked_amount,
                s.acked_cadence,
            ),
        )


def delete_budget_series(db_path: Path, key: str) -> None:
    with _connect(db_path) as con:
        _ = con.execute("DELETE FROM budget_series WHERE key = ?", (key,))


def get_budget_breaks(db_path: Path) -> dict[str, list[BudgetBreak]]:
    with _connect(db_path) as con:
        rows: list[tuple[object, ...]] = con.execute("""
            SELECT key, noted_on, old_amount, new_amount, old_cadence,
                   new_cadence, note
            FROM budget_breaks
            ORDER BY id ASC
            """).fetchall()
    result: dict[str, list[BudgetBreak]] = {}
    for r in rows:
        brk = BudgetBreak(
            key=str(r[0]),
            noted_on=str(r[1]),
            old_amount=_opt_float(r[2]),
            new_amount=_opt_float(r[3]),
            old_cadence=_opt_str(r[4]),
            new_cadence=_opt_str(r[5]),
            note=str(r[6]) if r[6] is not None else "",
        )
        result.setdefault(brk.key, []).append(brk)
    return result


def add_budget_break(db_path: Path, b: BudgetBreak) -> None:
    with _connect(db_path) as con:
        _ = con.execute(
            """
            INSERT INTO budget_breaks
                (key, noted_on, old_amount, new_amount, old_cadence, new_cadence, note)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                b.key,
                b.noted_on,
                b.old_amount,
                b.new_amount,
                b.old_cadence,
                b.new_cadence,
                b.note,
            ),
        )
