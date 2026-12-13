from datetime import date
from pathlib import Path
from typing import TypedDict

import duckdb

DEFAULT_PAGE_SIZE = 100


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
) -> QueryResult:
    clean_search = search.strip() if search and search.strip() else ""
    safe_page_size = max(1, page_size)

    if not parquet_path.exists():
        return empty_query_result(search=clean_search, page_size=safe_page_size)

    sel_years = sorted(set(years or []), reverse=True)
    sel_months = sorted(set(months or []))
    sel_categories = sorted({c.strip() for c in (categories or []) if c and c.strip()})

    p = str(parquet_path)
    with duckdb.connect(":memory:") as con:
        _ = con.execute("CREATE TEMP TABLE tx AS SELECT * FROM read_parquet(?)", [p])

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
