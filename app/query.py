from datetime import date
from pathlib import Path
from typing import TypedDict

import duckdb

DEFAULT_PAGE_SIZE = 50


def _load_tx(
    con: duckdb.DuckDBPyConnection,
    parquet_path: Path,
    hidden: list[str] | None = None,
) -> None:
    if hidden:
        placeholders = ", ".join(["?"] * len(hidden))
        _ = con.execute(
            f"""
            CREATE TEMP TABLE tx AS SELECT * FROM read_parquet(?)
            WHERE categorie NOT IN ({placeholders})
            """,  # noqa: S608
            [str(parquet_path), *hidden],
        )
    else:
        _ = con.execute(
            "CREATE TEMP TABLE tx AS SELECT * FROM read_parquet(?)",
            [str(parquet_path)],
        )


def list_categories(parquet_path: Path) -> list[str]:
    if not parquet_path.exists():
        return []
    with duckdb.connect(":memory:") as con:
        rows = con.execute(
            "SELECT DISTINCT categorie FROM read_parquet(?) ORDER BY categorie ASC",
            [str(parquet_path)],
        ).fetchall()
    return [r[0] for r in rows if isinstance(r[0], str)]


def _build_where(
    years: list[int] | None = None,
    months: list[int] | None = None,
    categories: list[str] | None = None,
    search: str | None = None,
) -> tuple[str, list[int | str]]:
    clauses: list[str] = []
    params: list[int | str] = []

    if years:
        placeholders = ", ".join(["?"] * len(years))
        clauses.append(f"year IN ({placeholders})")
        params.extend(years)

    if months:
        placeholders = ", ".join(["?"] * len(months))
        clauses.append(f"month IN ({placeholders})")
        params.extend(months)

    if categories:
        placeholders = ", ".join(["?"] * len(categories))
        clauses.append(f"categorie IN ({placeholders})")
        params.extend(categories)

    if search:
        terms = [t.strip() for t in search.split() if t.strip()]
        for term in terms:
            clauses.append("""
                strip_accents(lower(
                    coalesce(description, '') || ' ' ||
                    coalesce(nom_original, '') || ' ' ||
                    coalesce(nom_personnalise, '') || ' ' ||
                    coalesce(magasin, '') || ' ' ||
                    coalesce(categorie, '') || ' ' ||
                    coalesce(etiquette, '') || ' ' ||
                    coalesce(type_paiement, '') || ' ' ||
                    coalesce(compte, '')
                )) LIKE '%' || strip_accents(lower(?)) || '%'
                """)
            params.append(term)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where_sql, params


def _build_page_items(current_page: int, total_pages: int) -> list[int | None]:
    if total_pages <= 1:
        return [1] if total_pages == 1 else []
    pages = sorted(
        {
            1,
            total_pages,
            *(
                p
                for p in range(current_page - 1, current_page + 2)
                if 1 <= p <= total_pages
            ),
        }
    )
    items: list[int | None] = []
    for p in pages:
        if items and items[-1] is not None:
            gap = p - items[-1]
            if gap == 2:
                items.append(items[-1] + 1)
            elif gap > 2:
                items.append(None)
        items.append(p)
    return items


class QueryResult(TypedDict):
    has_data: bool
    rows: list[dict[str, object]]
    available_years: list[int]
    available_months: list[int]
    available_categories: list[str]
    selected_years: list[int]
    selected_months: list[int]
    selected_categories: list[str]
    search_query: str
    total: float
    total_count: int
    page: int
    page_size: int
    total_pages: int
    start_row: int
    end_row: int
    page_items: list[int | None]


def empty_query_result(
    search: str = "",
    page_size: int = DEFAULT_PAGE_SIZE,
) -> QueryResult:
    return {
        "has_data": False,
        "rows": [],
        "available_years": [],
        "available_months": [],
        "available_categories": [],
        "selected_years": [],
        "selected_months": [],
        "selected_categories": [],
        "search_query": search,
        "total": 0.0,
        "total_count": 0,
        "page": 1,
        "page_size": max(1, page_size),
        "total_pages": 1,
        "start_row": 0,
        "end_row": 0,
        "page_items": [],
    }


def query_records(
    parquet_path: Path,
    years: list[int] | None = None,
    months: list[int] | None = None,
    categories: list[str] | None = None,
    search: str | None = None,
    default_current_month: bool = False,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    hidden: list[str] | None = None,
) -> QueryResult:
    clean_search = search.strip() if search and search.strip() else ""
    safe_page_size = max(1, page_size)

    if not parquet_path.exists():
        return empty_query_result(search=clean_search, page_size=safe_page_size)

    sel_years = sorted(set(years or []), reverse=True)
    sel_months = sorted(set(months or []))
    sel_categories = sorted({c.strip() for c in (categories or []) if c and c.strip()})

    with duckdb.connect(":memory:") as con:
        _load_tx(con, parquet_path, hidden)

        if default_current_month and not (
            sel_years or sel_months or sel_categories or clean_search
        ):
            today = date.today()
            has_current = con.execute(
                "SELECT 1 FROM tx WHERE year = ? AND month = ? LIMIT 1",
                [today.year, today.month],
            ).fetchone()
            if has_current:
                sel_years = [today.year]
                sel_months = [today.month]
            else:
                latest = con.execute(
                    "SELECT year, month FROM tx ORDER BY date DESC, id DESC LIMIT 1"
                ).fetchone()
                if latest:
                    sel_years = [latest[0]]
                    sel_months = [latest[1]]

        w_y, p_y = _build_where(
            months=sel_months, categories=sel_categories, search=clean_search
        )
        available_years = [
            r[0]
            for r in con.execute(
                f"SELECT DISTINCT year FROM tx {w_y} ORDER BY year DESC",  # noqa: S608
                p_y,
            ).fetchall()
        ]

        w_m, p_m = _build_where(
            years=sel_years, categories=sel_categories, search=clean_search
        )
        available_months = [
            r[0]
            for r in con.execute(
                f"SELECT DISTINCT month FROM tx {w_m} ORDER BY month ASC",  # noqa: S608
                p_m,
            ).fetchall()
        ]

        w_c, p_c = _build_where(years=sel_years, months=sel_months, search=clean_search)
        available_categories = [
            r[0]
            for r in con.execute(
                f"SELECT DISTINCT categorie FROM tx {w_c} ORDER BY categorie ASC",  # noqa: S608
                p_c,
            ).fetchall()
        ]

        valid_years = [y for y in sel_years if y in available_years]
        valid_months = [m for m in sel_months if m in available_months]
        valid_categories = [c for c in sel_categories if c in available_categories]

        w_rows, p_rows = _build_where(
            years=valid_years,
            months=valid_months,
            categories=valid_categories,
            search=clean_search,
        )

        stats = con.execute(
            f"SELECT COUNT(*), COALESCE(SUM(amount), 0.0) FROM tx {w_rows}",  # noqa: S608
            p_rows,
        ).fetchone()
        total_count = stats[0] if stats and isinstance(stats[0], int) else 0
        total = float(stats[1]) if stats and isinstance(stats[1], (int, float)) else 0.0

        total_pages = max(1, (total_count + safe_page_size - 1) // safe_page_size)
        current_page = min(max(1, page), total_pages)
        offset = (current_page - 1) * safe_page_size

        sql = f"""
            SELECT id, date, year, month, description, nom_original, nom_personnalise,
                   depense, revenu, amount, magasin, type_paiement, categorie,
                   statut, etiquette, compte
            FROM tx
            {w_rows}
            ORDER BY date DESC, id DESC
            LIMIT ? OFFSET ?
        """  # noqa: S608
        cursor = con.execute(sql, [*p_rows, safe_page_size, offset])
        cols = [d[0] for d in cursor.description]
        rows = [dict(zip(cols, r, strict=True)) for r in cursor.fetchall()]

    return {
        "has_data": True,
        "rows": rows,
        "available_years": available_years,
        "available_months": available_months,
        "available_categories": available_categories,
        "selected_years": valid_years,
        "selected_months": valid_months,
        "selected_categories": valid_categories,
        "search_query": clean_search,
        "total": total,
        "total_count": total_count,
        "page": current_page,
        "page_size": safe_page_size,
        "total_pages": total_pages,
        "start_row": offset + 1 if total_count > 0 else 0,
        "end_row": min(offset + len(rows), total_count),
        "page_items": _build_page_items(current_page, total_pages),
    }


def _month_range(keys: list[tuple[int, int]]) -> list[tuple[int, int]]:
    start, end = keys[0], keys[-1]
    result: list[tuple[int, int]] = []
    year, month = start
    while (year, month) <= end:
        result.append((year, month))
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return result


def _chart_label(year: int, month: int, comparison: bool) -> str:
    return f"{month:02d}" if comparison else f"{year}-{month:02d}"


def query_chart_data(
    parquet_path: Path,
    years: list[int] | None = None,
    months: list[int] | None = None,
    categories: list[str] | None = None,
    search: str | None = None,
    hidden: list[str] | None = None,
) -> dict[str, object]:
    empty: dict[str, object] = {
        "labels": [],
        "spend_series": [],
        "flow_series": [],
        "categories": [],
        "merchants": [],
        "tags": [],
    }
    if not parquet_path.exists():
        return empty

    sel_years = sorted(set(years or []))
    where, params = _build_where(
        years=sel_years, months=months, categories=categories, search=search
    )
    comparison = len(sel_years) >= 2

    with duckdb.connect(":memory:") as con:
        _load_tx(con, parquet_path, hidden)
        grouped = con.execute(
            f"""
            SELECT year, month, categorie, etiquette, magasin,
                   COALESCE(SUM(depense), 0), COALESCE(SUM(revenu), 0)
            FROM tx
            {where}
            GROUP BY year, month, categorie, etiquette, magasin
            """,  # noqa: S608
            params,
        ).fetchall()

    if not grouped:
        return empty

    present: set[tuple[int, int]] = set()
    spend: dict[str, float] = {}
    income: dict[str, float] = {}
    per_year: dict[int, dict[str, float]] = {}
    by_cat: dict[str, dict[str, float]] = {}
    by_tag: dict[str, dict[str, float]] = {}
    cat_total: dict[str, float] = {}
    mag_total: dict[str, float] = {}

    for row in grouped:
        if (
            len(row) < 7
            or not isinstance(row[0], int)
            or not isinstance(row[1], int)
            or not isinstance(row[5], (int, float))
            or not isinstance(row[6], (int, float))
        ):
            continue
        year_i = row[0]
        month_i = row[1]
        cat = row[2] if isinstance(row[2], str) else ""
        tag = row[3] if isinstance(row[3], str) else ""
        mag = row[4] if isinstance(row[4], str) else ""
        label = _chart_label(year_i, month_i, comparison)
        d, r = float(row[5]), float(row[6])
        present.add((year_i, month_i))
        spend[label] = spend.get(label, 0.0) + d
        income[label] = income.get(label, 0.0) + r
        if comparison:
            year_spend = per_year.setdefault(year_i, {})
            year_spend[label] = year_spend.get(label, 0.0) + d
        if cat:
            cat_label = by_cat.setdefault(label, {})
            cat_label[cat] = cat_label.get(cat, 0.0) + d
            cat_total[cat] = cat_total.get(cat, 0.0) + d
        if tag:
            tag_label = by_tag.setdefault(label, {})
            tag_label[tag] = tag_label.get(tag, 0.0) + d
        if mag and d > 0:
            mag_total[mag] = mag_total.get(mag, 0.0) + d

    if not present:
        return empty

    spend_series: list[dict[str, object]]
    if comparison:
        labels = [f"{m:02d}" for m in range(1, 13)]
        spend_series = [
            {
                "label": year,
                "values": [
                    round(per_year.get(year, {}).get(lab, 0.0), 2) for lab in labels
                ],
            }
            for year in sel_years
        ]
    elif len(set(categories or [])) >= 2:
        labels = [f"{y}-{m:02d}" for y, m in _month_range(sorted(present))]
        sel_cats = sorted(set(categories or []))
        spend_series = [
            {
                "label": cat,
                "values": [
                    round(by_cat.get(lab, {}).get(cat, 0.0), 2) for lab in labels
                ],
            }
            for cat in sel_cats
        ]
    else:
        labels = [f"{y}-{m:02d}" for y, m in _month_range(sorted(present))]
        spend_series = [
            {
                "label": "total",
                "values": [round(spend.get(lab, 0.0), 2) for lab in labels],
            }
        ]

    flow_series: list[dict[str, object]] = [
        {
            "label": "expenses",
            "values": [round(spend.get(lab, 0.0), 2) for lab in labels],
        },
        {
            "label": "income",
            "values": [round(income.get(lab, 0.0), 2) for lab in labels],
        },
    ]

    categories_out = [
        {"name": name, "value": round(total, 2)}
        for name, total in sorted(cat_total.items(), key=lambda kv: -kv[1])
        if total > 0.005
    ]

    merchants_out = [
        {"name": name, "value": round(total, 2)}
        for name, total in sorted(
            ((name, total) for name, total in mag_total.items() if total > 0.005),
            key=lambda kv: -kv[1],
        )[:10]
    ]

    tag_totals: dict[str, float] = {}
    for per_label in by_tag.values():
        for tag, value in per_label.items():
            tag_totals[tag] = tag_totals.get(tag, 0.0) + value
    top_tags = sorted(tag_totals, key=lambda tag: -tag_totals[tag])[:8]
    tags_out = [
        {
            "label": tag,
            "values": [round(by_tag.get(lab, {}).get(tag, 0.0), 2) for lab in labels],
        }
        for tag in top_tags
    ]

    return {
        "labels": labels,
        "spend_series": spend_series,
        "flow_series": flow_series,
        "categories": categories_out,
        "merchants": merchants_out,
        "tags": tags_out,
    }


def _build_bilans_where(
    bilan_types: list[str] | None = None,
    categories: list[str] | None = None,
    accounts: list[str] | None = None,
    search: str | None = None,
) -> tuple[str, list[str]]:
    clauses: list[str] = []
    params: list[str] = []

    if bilan_types:
        placeholders = ", ".join(["?"] * len(bilan_types))
        clauses.append(f"type IN ({placeholders})")
        params.extend(bilan_types)

    if categories:
        placeholders = ", ".join(["?"] * len(categories))
        clauses.append(f"categorie IN ({placeholders})")
        params.extend(categories)

    if accounts:
        placeholders = ", ".join(["?"] * len(accounts))
        clauses.append(f"compte IN ({placeholders})")
        params.extend(accounts)

    if search:
        terms = [t.strip() for t in search.split() if t.strip()]
        for term in terms:
            clauses.append("""
                strip_accents(lower(
                    coalesce(type, '') || ' ' ||
                    coalesce(categorie, '') || ' ' ||
                    coalesce(compte, '') || ' ' ||
                    coalesce(notes, '')
                )) LIKE '%' || strip_accents(lower(?)) || '%'
                """)
            params.append(term)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where_sql, params


class BilansFilters(TypedDict):
    has_data: bool
    available_types: list[str]
    available_categories: list[str]
    available_accounts: list[str]


def query_bilans_filters(parquet_path: Path) -> BilansFilters:
    if not parquet_path.exists():
        return {
            "has_data": False,
            "available_types": [],
            "available_categories": [],
            "available_accounts": [],
        }

    with duckdb.connect(":memory:") as con:
        _ = con.execute(
            "CREATE TEMP TABLE bl AS SELECT * FROM read_parquet(?)",
            [str(parquet_path)],
        )
        types = [
            r[0]
            for r in con.execute(
                "SELECT DISTINCT type FROM bl ORDER BY type ASC"
            ).fetchall()
            if isinstance(r[0], str)
        ]
        categories = [
            r[0]
            for r in con.execute(
                "SELECT DISTINCT categorie FROM bl ORDER BY categorie ASC"
            ).fetchall()
            if isinstance(r[0], str)
        ]
        accounts = [
            r[0]
            for r in con.execute(
                "SELECT DISTINCT compte FROM bl ORDER BY compte ASC"
            ).fetchall()
            if isinstance(r[0], str)
        ]

    return {
        "has_data": bool(types or categories or accounts),
        "available_types": types,
        "available_categories": categories,
        "available_accounts": accounts,
    }


def _pct_series(values: list[float | None]) -> list[float | None]:
    base_idx: int | None = None
    base_val: float | None = None
    for idx, val in enumerate(values):
        if val is not None and val > 0:
            base_idx = idx
            base_val = val
            break
    if base_idx is None or base_val is None:
        return [None for _ in values]
    result: list[float | None] = []
    for idx, val in enumerate(values):
        if idx < base_idx or val is None:
            result.append(None)
        else:
            result.append(round(((val - base_val) / base_val) * 100.0, 2))
    return result


def query_bilans_data(
    parquet_path: Path,
    bilan_types: list[str] | None = None,
    categories: list[str] | None = None,
    accounts: list[str] | None = None,
    search: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
) -> dict[str, object]:
    empty: dict[str, object] = {
        "dates": [],
        "from_date": None,
        "to_date": None,
        "summary": None,
        "net_worth_series": [],
        "category_series": [],
        "account_series": [],
        "comparison": [],
    }
    if not parquet_path.exists():
        return empty

    where, params = _build_bilans_where(
        bilan_types=bilan_types,
        categories=categories,
        accounts=accounts,
        search=search,
    )
    with duckdb.connect(":memory:") as con:
        _ = con.execute(
            "CREATE TEMP TABLE bl AS SELECT * FROM read_parquet(?)",
            [str(parquet_path)],
        )
        rows = con.execute(
            f"""
            SELECT date, type, categorie, compte, montant, notes
            FROM bl
            {where}
            ORDER BY date ASC, type ASC, categorie ASC, compte ASC
            """,  # noqa: S608
            params,
        ).fetchall()

    if not rows:
        return empty

    dates_set: set[str] = set()
    assets_by_date: dict[str, float] = {}
    liab_by_date: dict[str, float] = {}
    cat_totals: dict[tuple[str, str], dict[str, float]] = {}
    acct_vals: dict[tuple[str, str, str], dict[str, float]] = {}
    acct_notes: dict[tuple[str, str, str], dict[str, str]] = {}

    for row in rows:
        if (
            len(row) < 6
            or not isinstance(row[0], (date, str))
            or not isinstance(row[4], (int, float))
        ):
            continue
        dt_str = row[0].isoformat() if isinstance(row[0], date) else row[0][:10]
        b_type = row[1] if isinstance(row[1], str) else ""
        cat = row[2] if isinstance(row[2], str) else ""
        compte = row[3] if isinstance(row[3], str) else ""
        montant = float(row[4])
        notes = row[5] if isinstance(row[5], str) else ""

        dates_set.add(dt_str)
        if b_type == "Actifs":
            assets_by_date[dt_str] = assets_by_date.get(dt_str, 0.0) + montant
        else:
            liab_by_date[dt_str] = liab_by_date.get(dt_str, 0.0) + montant

        cat_key = (b_type, cat)
        cat_map = cat_totals.setdefault(cat_key, {})
        cat_map[dt_str] = cat_map.get(dt_str, 0.0) + montant

        acct_key = (b_type, cat, compte)
        acct_map = acct_vals.setdefault(acct_key, {})
        acct_map[dt_str] = acct_map.get(dt_str, 0.0) + montant
        if notes:
            acct_notes.setdefault(acct_key, {})[dt_str] = notes

    dates = sorted(dates_set)
    if not dates:
        return empty

    assets_series = [round(assets_by_date.get(d, 0.0), 2) for d in dates]
    liab_series = [round(liab_by_date.get(d, 0.0), 2) for d in dates]
    net_series = [
        round(a - p, 2) for a, p in zip(assets_series, liab_series, strict=True)
    ]

    net_worth_series = [
        {"label": "assets", "values": assets_series},
        {"label": "liabilities", "values": liab_series},
        {"label": "net_worth", "values": net_series},
    ]

    # Category mix over time (Passifs plotted as negative so stack reflects net impact)
    category_series: list[dict[str, object]] = []
    for (b_type, cat), by_date in sorted(
        cat_totals.items(),
        key=lambda kv: (0 if kv[0][0] == "Actifs" else 1, -sum(kv[1].values())),
    ):
        sign = 1.0 if b_type == "Actifs" else -1.0
        category_series.append(
            {
                "label": cat,
                "type": b_type,
                "values": [round(sign * by_date.get(d, 0.0), 2) for d in dates],
            }
        )

    # Account series over time (disambiguate label only if compte name collides)
    compte_counts: dict[str, int] = {}
    for _, _, compte in acct_vals:
        compte_counts[compte] = compte_counts.get(compte, 0) + 1

    account_series: list[dict[str, object]] = []
    for key in sorted(
        acct_vals,
        key=lambda k: (
            0 if k[0] == "Actifs" else 1,
            -acct_vals[k].get(dates[-1], 0.0),
            k[2],
        ),
    ):
        b_type, cat, compte = key
        by_date = acct_vals[key]
        vals: list[float | None] = [
            round(by_date[d], 2) if d in by_date else None for d in dates
        ]
        label = f"{compte} ({cat})" if compte_counts[compte] > 1 else compte
        account_series.append(
            {
                "label": label,
                "type": b_type,
                "category": cat,
                "values": vals,
                "pct_values": _pct_series(vals),
            }
        )

    # Date-to-date comparison defaults: previous snapshot -> latest snapshot
    sel_to = to_date if to_date in dates_set else dates[-1]
    default_from = dates[-2] if len(dates) >= 2 else dates[0]
    sel_from = from_date if from_date in dates_set else default_from
    if sel_from > sel_to:
        sel_from, sel_to = sel_to, sel_from

    comparison: list[dict[str, object]] = []
    for key in sorted(
        acct_vals,
        key=lambda k: (0 if k[0] == "Actifs" else 1, k[1], k[2]),
    ):
        b_type, cat, compte = key
        by_date = acct_vals[key]
        start_val = by_date.get(sel_from)
        end_val = by_date.get(sel_to)
        if start_val is None and end_val is None:
            continue
        delta = round((end_val or 0.0) - (start_val or 0.0), 2)
        pct: float | None = None
        if start_val is not None and end_val is not None and start_val > 0:
            pct = round(((end_val - start_val) / start_val) * 100.0, 2)
        notes_map = acct_notes.get(key, {})
        note = notes_map.get(sel_to) or notes_map.get(sel_from) or ""
        comparison.append(
            {
                "type": b_type,
                "category": cat,
                "account": compte,
                "start_amount": round(start_val, 2) if start_val is not None else None,
                "end_amount": round(end_val, 2) if end_val is not None else None,
                "delta": delta,
                "pct_change": pct,
                "notes": note,
            }
        )

    latest_assets = assets_series[-1]
    latest_liab = liab_series[-1]
    latest_net = net_series[-1]
    prev_assets = assets_series[-2] if len(dates) >= 2 else None
    prev_liab = liab_series[-2] if len(dates) >= 2 else None
    prev_net = net_series[-2] if len(dates) >= 2 else None
    net_delta = round(latest_net - prev_net, 2) if prev_net is not None else None
    net_pct = (
        round((net_delta / abs(prev_net)) * 100.0, 2)
        if net_delta is not None and prev_net is not None and abs(prev_net) > 0
        else None
    )

    return {
        "dates": dates,
        "from_date": sel_from,
        "to_date": sel_to,
        "summary": {
            "latest_date": dates[-1],
            "prev_date": dates[-2] if len(dates) >= 2 else None,
            "assets": latest_assets,
            "liabilities": latest_liab,
            "net_worth": latest_net,
            "assets_delta": (
                round(latest_assets - prev_assets, 2)
                if prev_assets is not None
                else None
            ),
            "liabilities_delta": (
                round(latest_liab - prev_liab, 2) if prev_liab is not None else None
            ),
            "net_worth_delta": net_delta,
            "net_worth_pct": net_pct,
        },
        "net_worth_series": net_worth_series,
        "category_series": category_series,
        "account_series": account_series,
        "comparison": comparison,
    }
