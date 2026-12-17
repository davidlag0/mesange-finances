import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qs, urlencode

import duckdb
from babel.numbers import format_currency, format_decimal
from fastapi import FastAPI, File, Form, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import Environment
from jinja2.ext import InternationalizationExtension
from pyarrow import ArrowException
from python_calamine import CalamineError

from app.auth import AdminUser, CurrentUser, User, resolve_user_from_request
from app.db import (
    get_hidden_categories,
    get_locale_pref,
    set_hidden_categories,
    set_locale_pref,
)
from app.i18n import current_locale, html_lang, ngettext, resolve_locale
from app.i18n import gettext as _
from app.ingest import write_bilans_parquet, write_records_parquet
from app.query import (
    QueryResult,
    empty_query_result,
    list_categories,
    query_bilans_data,
    query_bilans_filters,
    query_chart_data,
    query_records,
)


def format_cad(value: float | None) -> str:
    if value is None:
        return ""
    if abs(float(value)) < 0.005:
        value = 0.0
    return format_currency(value, "CAD", locale=current_locale.get())


def format_int(value: float | None) -> str:
    if value is None:
        return ""
    return format_decimal(value, format="#,##0", locale=current_locale.get())


def _template_context(_request: Request) -> dict[str, object]:
    return {"html_lang": html_lang}


class _I18nExtension(InternationalizationExtension):
    def __init__(self, environment: Environment) -> None:
        super().__init__(environment)
        self._install_callables(_, ngettext, newstyle=True)


app = FastAPI(title="Mésange Finances")
BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"
templates = Jinja2Templates(
    directory=str(BASE_DIR / "templates"),
    context_processors=[_template_context],
)
templates.env.add_extension(_I18nExtension)
templates.env.filters["cad"] = format_cad
templates.env.filters["fmt_int"] = format_int
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
FAVICON_PATH = STATIC_DIR / "favicon.ico"

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
RECORDS_PARQUET = DATA_DIR / "records.parquet"
BILANS_PARQUET = DATA_DIR / "bilans.parquet"
APP_DB = DATA_DIR / "app.db"
FILTER_COOKIE = "ledger_filters"
FILTER_COOKIE_MAX_AGE = 60 * 60 * 24 * 30  # 30 days


@app.middleware("http")
async def request_context_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    if request.url.path == "/healthz" or request.url.path.startswith("/static"):
        return await call_next(request)

    user = resolve_user_from_request(request)
    request.state.user = user

    user_pref = get_locale_pref(APP_DB, user.user_id) if user else None
    locale = resolve_locale(request, user_pref=user_pref)

    token = current_locale.set(locale)
    try:
        return await call_next(request)
    finally:
        current_locale.reset(token)


def _parse_int_list(values: list[str] | None) -> list[int]:
    if not values:
        return []
    result: list[int] = []
    for raw in values:
        for part in raw.split(","):
            item = part.strip()
            if item:
                result.append(int(item))
    return result


def _parse_str_list(values: list[str] | None) -> list[str]:
    if not values:
        return []
    result: list[str] = []
    for raw in values:
        item = raw.strip()
        if item:
            result.append(item)
    return result


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    return FileResponse(FAVICON_PATH, media_type="image/x-icon")


def _stored_filters(
    request: Request,
    year: list[str] | None,
    month: list[str] | None,
    category: list[str] | None,
    q: str | None,
) -> tuple[list[str] | None, list[str] | None, list[str] | None, str | None]:
    if any([year, month, category, q]):
        return year, month, category, q
    stored = parse_qs(request.cookies.get(FILTER_COOKIE, ""))
    return (
        stored.get("year"),
        stored.get("month"),
        stored.get("category"),
        (stored.get("q") or [None])[0],
    )


def _set_filters_cookie(
    response: Response,
    year: list[str] | None,
    month: list[str] | None,
    category: list[str] | None,
    q: str | None,
) -> None:
    response.set_cookie(
        FILTER_COOKIE,
        urlencode(
            {
                "year": year or [],
                "month": month or [],
                "category": category or [],
                "q": q or "",
            },
            doseq=True,
        ),
        max_age=FILTER_COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
    )


@app.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    user: CurrentUser,
    year: Annotated[list[str] | None, Query()] = None,
    month: Annotated[list[str] | None, Query()] = None,
    category: Annotated[list[str] | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
) -> HTMLResponse:
    year, month, category, q = _stored_filters(request, year, month, category, q)
    error: str | None = None
    try:
        data = query_records(
            RECORDS_PARQUET,
            years=_parse_int_list(year),
            months=_parse_int_list(month),
            categories=_parse_str_list(category),
            search=q,
            default_current_month=True,
            page=page,
            hidden=get_hidden_categories(APP_DB),
        )
    except (duckdb.Error, OSError) as exc:
        error = _("Query failed: %(error)s") % {"error": exc}
        data: QueryResult = empty_query_result(search=(q or "").strip())

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            **data,
            "user": user,
            "active_nav": "ledger",
            "oob_filter": False,
            "error": error,
        },
    )


@app.get("/records", response_class=HTMLResponse)
def records_partial(
    request: Request,
    user: CurrentUser,
    year: Annotated[list[str] | None, Query()] = None,
    month: Annotated[list[str] | None, Query()] = None,
    category: Annotated[list[str] | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    refresh_filters: Annotated[bool, Query()] = False,
) -> HTMLResponse:
    error: str | None = None
    try:
        data = query_records(
            RECORDS_PARQUET,
            years=_parse_int_list(year),
            months=_parse_int_list(month),
            categories=_parse_str_list(category),
            search=q,
            page=page,
            hidden=get_hidden_categories(APP_DB),
        )
    except (duckdb.Error, OSError) as exc:
        error = _("Query failed: %(error)s") % {"error": exc}
        data: QueryResult = empty_query_result(search=(q or "").strip())

    response = templates.TemplateResponse(
        request=request,
        name="partials/records_table.html",
        context={
            **data,
            "user": user,
            "oob_filter": refresh_filters,
            "error": error,
        },
    )
    _set_filters_cookie(response, year, month, category, q)
    return response


@app.get("/charts", response_class=HTMLResponse)
def charts_page(
    request: Request,
    user: CurrentUser,
    year: Annotated[list[str] | None, Query()] = None,
    month: Annotated[list[str] | None, Query()] = None,
    category: Annotated[list[str] | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
) -> HTMLResponse:
    year, month, category, q = _stored_filters(request, year, month, category, q)
    data = query_records(
        RECORDS_PARQUET,
        years=_parse_int_list(year),
        months=_parse_int_list(month),
        categories=_parse_str_list(category),
        search=q,
        default_current_month=False,
        page=1,
        hidden=get_hidden_categories(APP_DB),
    )
    return templates.TemplateResponse(
        request=request,
        name="charts.html",
        context={
            **data,
            "user": user,
            "active_nav": "charts",
            "oob_filter": False,
            "charts_mode": True,
        },
    )


@app.get("/charts/data")
def charts_data(
    response: Response,
    user: CurrentUser,
    year: Annotated[list[str] | None, Query()] = None,
    month: Annotated[list[str] | None, Query()] = None,
    category: Annotated[list[str] | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
) -> dict[str, object]:
    _ = user
    data = query_chart_data(
        RECORDS_PARQUET,
        years=_parse_int_list(year),
        months=_parse_int_list(month),
        categories=_parse_str_list(category),
        search=q,
        hidden=get_hidden_categories(APP_DB),
    )
    _set_filters_cookie(response, year, month, category, q)
    return data


@app.get("/bilans", response_class=HTMLResponse)
def bilans_page(
    request: Request,
    user: CurrentUser,
) -> HTMLResponse:
    filters = query_bilans_filters(BILANS_PARQUET)
    return templates.TemplateResponse(
        request=request,
        name="bilans.html",
        context={
            **filters,
            "user": user,
            "active_nav": "bilans",
        },
    )


@app.get("/bilans/data")
def bilans_data(
    user: CurrentUser,
    bilan_type: Annotated[list[str] | None, Query()] = None,
    category: Annotated[list[str] | None, Query()] = None,
    account: Annotated[list[str] | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
    from_date: Annotated[str | None, Query()] = None,
    to_date: Annotated[str | None, Query()] = None,
) -> dict[str, object]:
    _ = user
    return query_bilans_data(
        BILANS_PARQUET,
        bilan_types=_parse_str_list(bilan_type),
        categories=_parse_str_list(category),
        accounts=_parse_str_list(account),
        search=q,
        from_date=from_date,
        to_date=to_date,
    )


@app.get("/profile", response_class=HTMLResponse)
def profile_page(
    request: Request,
    user: CurrentUser,
    saved: Annotated[bool, Query()] = False,
) -> HTMLResponse:
    locale_pref = get_locale_pref(APP_DB, user.user_id)
    return templates.TemplateResponse(
        request=request,
        name="profile.html",
        context={
            "user": user,
            "active_nav": "profile",
            "locale_pref": locale_pref,
            "active_locale": current_locale.get(),
            "message": _("Preferences saved.") if saved else None,
        },
    )


@app.post("/profile/preferences")
def update_profile_preferences(
    user: CurrentUser,
    locale_pref: Annotated[str, Form()] = "auto",
) -> RedirectResponse:
    _ = set_locale_pref(APP_DB, user.user_id, locale_pref)
    return RedirectResponse(url="/profile?saved=1", status_code=303)


def _admin_context(
    user: User,
    message: str | None,
    error: str | None,
    hidden_message: str | None = None,
) -> dict[str, object]:
    return {
        "user": user,
        "active_nav": "admin",
        "message": message,
        "error": error,
        "hidden_message": hidden_message,
        "all_categories": list_categories(RECORDS_PARQUET),
        "hidden_categories": set(get_hidden_categories(APP_DB)),
    }


@app.get("/admin", response_class=HTMLResponse)
def admin_page(
    request: Request,
    user: AdminUser,
    hidden_saved: Annotated[bool, Query()] = False,
) -> HTMLResponse:
    hidden_message = _("Hidden categories saved.") if hidden_saved else None
    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context=_admin_context(user, None, None, hidden_message),
    )


@app.post("/admin/hidden-categories")
def update_hidden_categories(
    user: AdminUser,
    hidden_categories: Annotated[list[str] | None, Form()] = None,
) -> RedirectResponse:
    _ = user
    set_hidden_categories(APP_DB, hidden_categories or [])
    return RedirectResponse(
        url="/admin?hidden_saved=1#hidden-categories",
        status_code=303,
    )


@app.post("/upload", response_class=HTMLResponse)
async def upload_xlsx(
    request: Request,
    user: AdminUser,
    file: Annotated[UploadFile, File()],
    sheet_name: Annotated[str | None, Form()] = None,
) -> HTMLResponse:
    error: str | None = None
    message: str | None = None

    try:
        content = await file.read()
        sheet = sheet_name.strip() if sheet_name and sheet_name.strip() else None
        count = write_records_parquet(content, DATA_DIR, sheet_name=sheet)
        message = ngettext(
            "Uploaded '%(filename)s' (%(count)s record indexed).",
            "Uploaded '%(filename)s' (%(count)s records indexed).",
            count,
        ) % {"filename": file.filename, "count": format_int(count)}
        bilans_count = write_bilans_parquet(content, DATA_DIR)
        if bilans_count is not None:
            message = f"{message} " + (
                ngettext(
                    "%(count)s balance sheet entry indexed.",
                    "%(count)s balance sheet entries indexed.",
                    bilans_count,
                )
                % {"count": format_int(bilans_count)}
            )
    except (ValueError, OSError, CalamineError, ArrowException, duckdb.Error) as exc:
        error = _("Upload failed: %(error)s") % {"error": exc}

    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context=_admin_context(user, message, error),
    )
