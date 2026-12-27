import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from statistics import median
from typing import Literal, TypedDict

import duckdb

from app.db import (
    BudgetBreak,
    BudgetSeries,
    BudgetSettings,
    add_budget_break,
    delete_budget_series,
    get_budget_series,
    upsert_budget_series,
)
from app.query import _load_tx

Action = Literal["confirm", "reject", "retire", "restore", "accept", "keep"]


@dataclass(frozen=True)
class Cadence:
    name: str
    days: int
    tolerance: int
    min_occurrences: int
    per_year: int


CADENCES = (
    Cadence("biweekly", 14, 3, 6, 26),
    Cadence("monthly", 30, 6, 4, 12),
    Cadence("quarterly", 91, 8, 3, 4),
    Cadence("semiannual", 182, 12, 3, 2),
    Cadence("annual", 365, 14, 3, 1),
)
PER_YEAR = {c.name: c.per_year for c in CADENCES}
KINDS = ("expense", "income")
FIELDS = ("custom", "store", "bank", "desc")

MIN_REVIEW_CONFIDENCE = 0.35
MIN_COVERAGE = (
    0.7  # share of a name's payments (in the run's span) the run must explain
)
MAX_GAP_RATIO = 0.34  # share of cycles allowed to be "skipped" payments
DRIFT_PCT = 0.10
DRIFT_MIN_ABS = 1.0


@dataclass(frozen=True)
class Txn:
    id: int
    day: date
    amount: float  # always positive; kind says which side of the ledger
    kind: str
    custom: str  # nom_personnalise
    store: str  # magasin
    bank: str  # nom_original
    desc: str  # description
    category: str = ""  # categorie


@dataclass(frozen=True)
class Candidate:
    key: str
    kind: str
    name: str
    cadence: str
    per_year: int
    occurrences: int
    last_seen: date
    expected_next: date
    median_amount: float
    latest_amount: float
    confidence: float
    stale: bool
    history: tuple[float, ...]
    txn_ids: frozenset[int]
    category: str = ""


@dataclass(frozen=True)
class ActiveItem:
    key: str
    kind: str
    name: str
    cadence: str  # baseline cadence
    baseline_amount: float
    latest_amount: float
    per_year: int
    yearly: float
    monthly: float
    last_seen: date
    expected_next: date
    history: tuple[float, ...]
    drift_amount: bool
    drift_cadence: bool
    new_cadence: str
    breaks: tuple[BudgetBreak, ...]
    category: str = ""


class BudgetView(TypedDict):
    has_data: bool
    as_of: date | None
    expenses: list[ActiveItem]
    income: list[ActiveItem]
    lapsed: list[BudgetSeries]
    dismissed: list[BudgetSeries]
    review_expenses: list[Candidate]
    review_income: list[Candidate]
    monthly_expenses: float
    monthly_income: float
    monthly_net: float
    drift_count: int
    series_categories: dict[str, str]


def empty_budget_view() -> BudgetView:
    return {
        "has_data": False,
        "as_of": None,
        "expenses": [],
        "income": [],
        "lapsed": [],
        "dismissed": [],
        "review_expenses": [],
        "review_income": [],
        "monthly_expenses": 0.0,
        "monthly_income": 0.0,
        "monthly_net": 0.0,
        "drift_count": 0,
        "series_categories": {},
    }


@lru_cache(maxsize=65536)
def normalize(raw: str) -> str:
    text = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode()
    text = re.sub(r"\d+", " ", text.lower())
    text = re.sub(r"[^a-z ]+", " ", text)
    return " ".join(text.split())


def sparkline(values: Sequence[float]) -> str:
    width, height = 96.0, 24.0
    if len(values) < 2:
        return ""
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1.0
    step = width / (len(values) - 1)
    return " ".join(
        f"{i * step:.1f},{height - (v - lo) / span * height:.1f}"
        for i, v in enumerate(values)
    )


def reference_date(txns: list[Txn], today: date, settings: BudgetSettings) -> date:
    """'Now' for ended-series checks.

    With a configured cutoff ("data complete until"), that date is used and
    later rows were already dropped when loading. Otherwise it is the latest
    ledger date, never after today, so a lagging ledger does not make every
    recent series look ended.
    """
    if settings.until is not None:
        return settings.until
    latest = max((t.day for t in txns), default=today)
    return min(latest, today)


def _label(t: Txn, field: str) -> str:
    if field == "custom":
        return t.custom
    if field == "store":
        return t.store
    if field == "bank":
        return t.bank
    return t.desc


def _groups(txns: list[Txn], kind: str, field: str) -> dict[str, list[Txn]]:
    groups: dict[str, list[Txn]] = {}
    for t in txns:
        if t.kind != kind:
            continue
        norm = normalize(_label(t, field))
        if norm:
            groups.setdefault(norm, []).append(t)
    return groups


def _fit(gap_days: int, cad: Cadence) -> int:
    """1 if the gap is one cycle, 2 if two cycles (one skipped), else 0."""
    for k in (1, 2):
        if abs(gap_days - k * cad.days) <= cad.tolerance * k:
            return k
    return 0


def _prepare(
    items: list[Txn],
) -> tuple[list[date], dict[date, float], dict[date, list[int]]]:
    per_day: dict[date, float] = {}
    ids_by_day: dict[date, list[int]] = {}
    for t in items:
        per_day[t.day] = per_day.get(t.day, 0.0) + t.amount
        ids_by_day.setdefault(t.day, []).append(t.id)
    return sorted(per_day), per_day, ids_by_day


def _try_cadence(
    key: str,
    kind: str,
    name: str,
    category: str,
    days: list[date],
    ords: list[int],
    per_day: dict[date, float],
    ids_by_day: dict[date, list[int]],
    cad: Cadence,
    min_occ: int,
    ref: date,
    grace_cycles: int,
) -> tuple[Candidate | None, str]:
    n = len(days)
    # Longest chain of payments ending at each date, where consecutive members
    # are one cycle apart (or two, if a payment was skipped). Rows that are not
    # part of the chain are simply ignored, so stray payments don't break it.
    length = [1] * n
    skips = [0] * n
    prev = [-1] * n
    start_idx = list(range(n))
    max_gap = 2 * cad.days + 2 * cad.tolerance
    for i in range(1, n):
        oi = ords[i]
        for j in range(i - 1, -1, -1):
            gap = oi - ords[j]
            if gap > max_gap:
                break
            k = _fit(gap, cad)
            if k == 0:
                continue
            cand_len = length[j] + 1
            cand_skips = skips[j] + k - 1
            if (cand_len, -cand_skips) > (length[i], -skips[i]):
                length[i], skips[i], prev[i], start_idx[i] = (
                    cand_len,
                    cand_skips,
                    j,
                    start_idx[j],
                )

    reason = f"longest run that fits is {max(length)} payments, needs {min_occ}"
    failed = False
    # Latest end first: prefer the current regime over old history.
    for end in range(n - 1, -1, -1):
        count = length[end]
        if count < min_occ:
            continue
        coverage = count / (end - start_idx[end] + 1)
        cycles = count - 1 + skips[end]
        gap_ratio = skips[end] / cycles if cycles else 0.0
        if coverage < MIN_COVERAGE:
            if not failed:
                reason = (
                    f"run of {count} explains only {coverage:.0%} of this name's "
                    f"payments in its span (needs {MIN_COVERAGE:.0%})"
                )
                failed = True
            continue
        if gap_ratio > MAX_GAP_RATIO:
            if not failed:
                reason = (
                    f"run of {count} skips too many cycles ({gap_ratio:.0%} of cycles)"
                )
                failed = True
            continue

        members: list[int] = []
        cur = end
        while cur != -1:
            members.append(cur)
            cur = prev[cur]
        members.reverse()

        window = [days[m] for m in members]
        amounts = [per_day[d] for d in window]
        med = median(amounts)
        mad = median([abs(a - med) for a in amounts])
        spread = mad / med if med > 0 else 1.0
        amount_fit = max(0.0, 1.0 - spread)
        count_factor = min(1.0, (count + min_occ) / (3 * min_occ))
        confidence = (
            count_factor * (0.6 + 0.4 * amount_fit) * coverage * (1.0 - gap_ratio)
        )
        expected_next = window[-1] + timedelta(days=cad.days)
        cand = Candidate(
            key=key,
            kind=kind,
            name=name,
            cadence=cad.name,
            per_year=cad.per_year,
            occurrences=count,
            last_seen=window[-1],
            expected_next=expected_next,
            median_amount=round(med, 2),
            latest_amount=round(amounts[-1], 2),
            confidence=round(confidence, 2),
            stale=ref > expected_next + timedelta(days=cad.days * grace_cycles),
            history=tuple(round(a, 2) for a in amounts),
            txn_ids=frozenset(tid for d in window for tid in ids_by_day[d]),
            category=category,
        )
        return cand, "ok"
    return None, reason


def _best_candidate(
    key: str,
    kind: str,
    field: str,
    items: list[Txn],
    ref: date,
    preferred_cadence: str | None,
    grace_cycles: int,
) -> tuple[Candidate | None, list[str]]:
    days, per_day, ids_by_day = _prepare(items)
    if len(days) < 2:
        return None, ["fewer than 2 distinct payment dates"]
    ords = [d.toordinal() for d in days]
    latest = max(items, key=lambda t: (t.day, t.id))
    name = _label(latest, field)
    category = latest.category

    best: Candidate | None = None
    reasons: list[str] = []
    for cad in CADENCES:
        # A confirmed series keeps its cadence with a relaxed minimum so a
        # short interruption does not make it vanish.
        min_occ = 2 if preferred_cadence == cad.name else cad.min_occurrences
        if len(days) < min_occ:
            reasons.append(
                f"{cad.name}: only {len(days)} distinct dates, needs {min_occ}"
            )
            continue
        cand, why = _try_cadence(
            key,
            kind,
            name,
            category,
            days,
            ords,
            per_day,
            ids_by_day,
            cad,
            min_occ,
            ref,
            grace_cycles,
        )
        reasons.append(f"{cad.name}: {why}")
        if cand is not None and (
            best is None
            or (cand.confidence, cand.occurrences) > (best.confidence, best.occurrences)
        ):
            best = cand
    return best, reasons


@lru_cache(maxsize=16)
def _detect_candidates_cached(
    txns_tuple: tuple[Txn, ...],
    ref: date,
    preferred_items: tuple[tuple[str, str | None], ...],
    grace_cycles: int,
) -> tuple[Candidate, ...]:
    txns = list(txns_tuple)
    preferred = dict(preferred_items)
    found: list[Candidate] = []
    for kind in KINDS:
        for field in FIELDS:
            for norm, items in _groups(txns, kind, field).items():
                key = f"{kind}:{field}:{norm}"
                relaxed = key in preferred
                if len(items) < (2 if relaxed else 3):
                    continue
                cand = _best_candidate(
                    key, kind, field, items, ref, preferred.get(key), grace_cycles
                )[0]
                if cand is not None:
                    found.append(cand)

    # The same payments are usually found under several keys (custom name,
    # store, bank text, description). Keep one per payment set. A live series
    # beats an ended one covering the same payments, then keys already decided
    # win so confirmed and rejected series stay put.
    found.sort(
        key=lambda c: (
            c.stale,
            0 if c.key in preferred else 1,
            -c.confidence,
            -c.occurrences,
        )
    )
    kept: list[Candidate] = []
    by_tid: dict[int, list[int]] = {}
    for c in found:
        threshold = 0.5 * len(c.txn_ids)
        counts: dict[int, int] = {}
        overlaps = False
        for tid in c.txn_ids:
            for idx in by_tid.get(tid, ()):
                cnt = counts.get(idx, 0) + 1
                if cnt > threshold:
                    overlaps = True
                    break
                counts[idx] = cnt
            if overlaps:
                break
        if overlaps:
            continue
        idx = len(kept)
        kept.append(c)
        for tid in c.txn_ids:
            by_tid.setdefault(tid, []).append(idx)
    return tuple(kept)


def detect_candidates(
    txns: list[Txn],
    ref: date,
    preferred: dict[str, str | None],
    grace_cycles: int,
) -> list[Candidate]:
    """preferred: keys already confirmed -> their baseline cadence (or None)."""
    return list(
        _detect_candidates_cached(
            tuple(txns),
            ref,
            tuple(sorted(preferred.items())),
            grace_cycles,
        )
    )


def _active_item(
    s: BudgetSeries, c: Candidate, breaks: tuple[BudgetBreak, ...]
) -> ActiveItem:
    baseline = s.baseline_amount if s.baseline_amount is not None else c.median_amount
    cadence = s.baseline_cadence or c.cadence
    per_year = PER_YEAR.get(cadence, c.per_year)

    amount_off = abs(c.latest_amount - baseline) > max(
        DRIFT_MIN_ABS, DRIFT_PCT * baseline
    )
    amount_acked = (
        s.acked_amount is not None and abs(c.latest_amount - s.acked_amount) < 0.005
    )
    cadence_off = c.cadence != cadence and c.cadence != s.acked_cadence

    return ActiveItem(
        key=s.key,
        kind=s.kind,
        name=s.name,
        cadence=cadence,
        baseline_amount=round(baseline, 2),
        latest_amount=c.latest_amount,
        per_year=per_year,
        yearly=round(baseline * per_year, 2),
        monthly=round(baseline * per_year / 12, 2),
        last_seen=c.last_seen,
        expected_next=c.expected_next,
        history=c.history,
        drift_amount=amount_off and not amount_acked,
        drift_cadence=cadence_off,
        new_cadence=c.cadence,
        breaks=breaks,
        category=c.category,
    )


def build_budget_view(
    txns: list[Txn],
    series: dict[str, BudgetSeries],
    breaks: dict[str, list[BudgetBreak]],
    today: date,
    settings: BudgetSettings,
) -> BudgetView:
    ref = reference_date(txns, today, settings)
    preferred = {
        k: s.baseline_cadence for k, s in series.items() if s.status == "active"
    }
    cands = detect_candidates(txns, ref, preferred, settings.grace_cycles)
    by_key = {c.key: c for c in cands}

    items: list[ActiveItem] = []
    lapsed: list[BudgetSeries] = []
    dismissed: list[BudgetSeries] = []
    for key, s in series.items():
        if s.status != "active":
            dismissed.append(s)
            continue
        c = by_key.get(key)
        if c is None or c.stale:
            lapsed.append(s)
            continue
        items.append(_active_item(s, c, tuple(breaks.get(key, ()))))

    series_categories: dict[str, str] = {}
    missing_keys: dict[tuple[str, str, str], str] = {}
    for s in (*lapsed, *dismissed):
        c = by_key.get(s.key)
        if c is not None:
            series_categories[s.key] = c.category
        else:
            parts = s.key.split(":", 2)
            if len(parts) == 3:
                missing_keys[(parts[0], parts[1], parts[2])] = s.key
    if missing_keys:
        needed_fields = {k[1] for k in missing_keys}
        latest_match: dict[str, tuple[date, int, str]] = {}
        for t in txns:
            for field in needed_fields:
                norm = normalize(_label(t, field))
                s_key = missing_keys.get((t.kind, field, norm))
                if s_key is not None:
                    prev_m = latest_match.get(s_key)
                    if prev_m is None or (t.day, t.id) > (prev_m[0], prev_m[1]):
                        latest_match[s_key] = (t.day, t.id, t.category)
        for s_key, (_, _, cat) in latest_match.items():
            series_categories[s_key] = cat

    items.sort(key=lambda i: (-i.monthly, i.name.lower()))
    expenses = [i for i in items if i.kind == "expense"]
    income = [i for i in items if i.kind == "income"]

    review = sorted(
        (
            c
            for c in cands
            if c.key not in series
            and not c.stale
            and c.confidence >= MIN_REVIEW_CONFIDENCE
        ),
        key=lambda c: -c.confidence,
    )

    monthly_expenses = round(sum(i.monthly for i in expenses), 2)
    monthly_income = round(sum(i.monthly for i in income), 2)
    return {
        "has_data": bool(txns),
        "as_of": ref if txns else None,
        "expenses": expenses,
        "income": income,
        "lapsed": sorted(lapsed, key=lambda s: s.name.lower()),
        "dismissed": sorted(dismissed, key=lambda s: s.name.lower()),
        "review_expenses": [c for c in review if c.kind == "expense"],
        "review_income": [c for c in review if c.kind == "income"],
        "monthly_expenses": monthly_expenses,
        "monthly_income": monthly_income,
        "monthly_net": round(monthly_income - monthly_expenses, 2),
        "drift_count": sum(1 for i in items if i.drift_amount or i.drift_cadence),
        "series_categories": series_categories,
    }


def _candidate_for_key(
    txns: list[Txn],
    key: str,
    ref: date,
    preferred: dict[str, str | None],
    grace_cycles: int,
) -> Candidate | None:
    parts = key.split(":", 2)
    if len(parts) != 3:
        return None
    kind, field, norm = parts
    if kind not in KINDS or field not in FIELDS:
        return None
    items = [t for t in txns if t.kind == kind and normalize(_label(t, field)) == norm]
    relaxed = key in preferred
    if len(items) < (2 if relaxed else 3):
        return None
    return _best_candidate(
        key, kind, field, items, ref, preferred.get(key), grace_cycles
    )[0]


def apply_decision(
    db_path: Path,
    txns: list[Txn],
    key: str,
    action: Action,
    note: str,
    today: date,
    settings: BudgetSettings,
) -> None:
    series = get_budget_series(db_path)
    existing = series.get(key)

    if action == "restore":
        delete_budget_series(db_path, key)
        return

    if action in ("retire", "reject") and existing is not None:
        status = "retired" if action == "retire" else "rejected"
        upsert_budget_series(db_path, replace(existing, status=status))
        return

    ref = reference_date(txns, today, settings)
    preferred = {
        k: s.baseline_cadence for k, s in series.items() if s.status == "active"
    }
    cand = _candidate_for_key(txns, key, ref, preferred, settings.grace_cycles)

    if action == "confirm":
        if cand is None:
            return
        upsert_budget_series(
            db_path,
            BudgetSeries(
                key=key,
                name=cand.name,
                kind=cand.kind,
                status="active",
                baseline_amount=cand.median_amount,
                baseline_cadence=cand.cadence,
                acked_amount=None,
                acked_cadence=None,
            ),
        )
    elif action in ("retire", "reject"):
        status = "retired" if action == "retire" else "rejected"
        if cand is not None:
            upsert_budget_series(
                db_path,
                BudgetSeries(key, cand.name, cand.kind, status, None, None, None, None),
            )
    elif action == "keep":
        if existing is not None and cand is not None:
            upsert_budget_series(
                db_path,
                replace(
                    existing,
                    acked_amount=cand.latest_amount,
                    acked_cadence=cand.cadence,
                ),
            )
    elif action == "accept" and existing is not None and cand is not None:
        add_budget_break(
            db_path,
            BudgetBreak(
                key=key,
                noted_on=cand.last_seen.isoformat(),
                old_amount=existing.baseline_amount,
                new_amount=cand.latest_amount,
                old_cadence=existing.baseline_cadence,
                new_cadence=cand.cadence,
                note=note.strip()[:300],
            ),
        )
        upsert_budget_series(
            db_path,
            replace(
                existing,
                baseline_amount=cand.latest_amount,
                baseline_cadence=cand.cadence,
                acked_amount=None,
                acked_cadence=None,
            ),
        )


def _settings_lines(
    ref: date,
    today: date,
    hidden: list[str],
    ignored: list[str],
    settings: BudgetSettings,
) -> list[str]:
    if settings.until is not None:
        cutoff = f"{settings.until.isoformat()} (set in Admin; later rows are ignored)"
    else:
        cutoff = "not set (using the latest ledger date)"
    return [
        f"Data complete until: {cutoff}",
        f"Reference date for 'ended' checks: {ref.isoformat()} (today: {today.isoformat()})",
        f"A series is ended once it is more than {settings.grace_cycles} cycle(s) late.",
        "Hidden categories (excluded everywhere): " + (", ".join(hidden) or "none"),
        "Budget-ignored categories (excluded from the budget only): "
        + (", ".join(ignored) or "none"),
    ]


def explain(
    txns: list[Txn],
    query: str,
    today: date,
    hidden: list[str],
    ignored: list[str],
    settings: BudgetSettings,
) -> str:
    """Plain-text report on why names containing `query` were or weren't detected."""
    needle = normalize(query)
    if not needle:
        return "The search text must contain letters."
    ref = reference_date(txns, today, settings)
    lines: list[str] = []
    if txns:
        first = min(t.day for t in txns).isoformat()
        last = max(t.day for t in txns).isoformat()
        n_exp = sum(1 for t in txns if t.kind == "expense")
        lines.append(
            f"Rows considered: {len(txns)} ({n_exp} expenses, "
            f"{len(txns) - n_exp} income), {first} to {last}."
        )
    else:
        lines.append("Rows considered: none.")
    lines.extend(_settings_lines(ref, today, hidden, ignored, settings))
    lines.append("")

    blocks: list[str] = []
    for kind in KINDS:
        for field in FIELDS:
            for norm, items in sorted(_groups(txns, kind, field).items()):
                if needle not in norm:
                    continue
                days = sorted({t.day for t in items})
                key = f"{kind}:{field}:{norm}"
                cand, reasons = _best_candidate(
                    key, kind, field, items, ref, None, settings.grace_cycles
                )
                head = (
                    f'[{kind} / {field}] "{norm}": {len(items)} rows on '
                    f"{len(days)} dates, {days[0].isoformat()} to {days[-1].isoformat()}"
                )
                if cand is None:
                    result = "RESULT: no candidate"
                else:
                    result = (
                        f"RESULT: {cand.cadence}, {cand.occurrences} payments, "
                        f"last {cand.last_seen.isoformat()}, confidence {cand.confidence}"
                    )
                    if cand.stale:
                        result += " (ENDED: last payment is too old)"
                blocks.append(
                    "\n".join([head, *("   " + r for r in reasons), "   " + result])
                )

    if not blocks:
        lines.append(
            f'No payments with a name containing "{needle}" were found. Check the '
            "spelling, whether the rows are in a hidden or budget-ignored category, "
            "whether they are after the cutoff date, or whether the amount is in the "
            "depense/revenu column."
        )
    else:
        lines.extend(blocks[:25])
        if len(blocks) > 25:
            lines.append(f"... and {len(blocks) - 25} more groups.")
    return "\n\n".join(lines)


def recent_report(
    txns: list[Txn], kind: str, settings: BudgetSettings, limit: int = 40
) -> str:
    rows = sorted(
        (t for t in txns if t.kind == kind),
        key=lambda t: (t.day, t.id),
        reverse=True,
    )[:limit]
    header = f"Latest {len(rows)} {kind} rows, newest first"
    if settings.until is not None:
        header += (
            f" (cutoff {settings.until.isoformat()}: rows marked * are after it "
            "and ignored by the budget)"
        )
    lines = [header + ":", ""]
    for t in rows:
        after = settings.until is not None and t.day > settings.until
        lines.append(
            f"{'*' if after else ' '} {t.day.isoformat()}  {t.amount:>10.2f}  "
            f"custom={t.custom!r}  store={t.store!r}  bank={t.bank!r}  desc={t.desc!r}"
        )
    return "\n".join(lines)


@lru_cache(maxsize=8)
def _load_txns_cached(
    parquet_path_str: str,
    mtime_ns: int,
    size: int,
    hidden_key: tuple[str, ...],
    ignored_key: tuple[str, ...],
    until: date | None,
) -> tuple[Txn, ...]:
    _ = (mtime_ns, size)
    parquet_path = Path(parquet_path_str)
    clauses: list[str] = []
    params: list[object] = []
    if ignored_key:
        placeholders = ", ".join(["?"] * len(ignored_key))
        clauses.append(f"coalesce(categorie, '') NOT IN ({placeholders})")
        params.extend(ignored_key)
    if until is not None:
        clauses.append("CAST(date AS DATE) <= ?")
        params.append(until)
    where = " AND ".join(clauses) if clauses else "TRUE"

    with duckdb.connect(":memory:") as con:
        _load_tx(con, parquet_path, list(hidden_key) if hidden_key else None)
        rows = con.execute(
            f"""
            WITH base AS (SELECT * FROM tx WHERE {where})
            SELECT id, CAST(date AS DATE), CAST(depense AS DOUBLE), 'expense',
                   coalesce(nom_personnalise, ''), coalesce(magasin, ''),
                   coalesce(nom_original, ''), coalesce(description, ''),
                   coalesce(categorie, '')
            FROM base WHERE depense > 0
            UNION ALL
            SELECT id, CAST(date AS DATE), CAST(revenu AS DOUBLE), 'income',
                   coalesce(nom_personnalise, ''), coalesce(magasin, ''),
                   coalesce(nom_original, ''), coalesce(description, ''),
                   coalesce(categorie, '')
            FROM base WHERE revenu > 0
            """,  # noqa: S608
            params,
        ).fetchall()
    return tuple(
        Txn(
            id=int(r[0]),
            day=r[1],
            amount=float(r[2]),
            kind="income" if r[3] == "income" else "expense",
            custom=str(r[4]),
            store=str(r[5]),
            bank=str(r[6]),
            desc=str(r[7]),
            category=str(r[8]),
        )
        for r in rows
        if r[0] is not None and isinstance(r[1], date) and r[2] is not None
    )


def load_txns(
    parquet_path: Path,
    hidden: list[str] | None = None,
    ignored: list[str] | None = None,
    until: date | None = None,
) -> list[Txn]:
    if not parquet_path.exists():
        return []
    stat = parquet_path.stat()
    return list(
        _load_txns_cached(
            str(parquet_path),
            stat.st_mtime_ns,
            stat.st_size,
            tuple(hidden or ()),
            tuple(ignored or ()),
            until,
        )
    )
