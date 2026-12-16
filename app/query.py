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
            f"CREATE TEMP TABLE tx AS SELECT * FROM read_parquet(?) "  # noqa: S608
            f"WHERE categorie NOT IN ({placeholders})",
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
