import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Annotated, Literal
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
from app.budget import (
    Action,
    BudgetView,
    Txn,
    apply_decision,
    build_budget_view,
    empty_budget_view,
    explain,
    load_txns,
    recent_report,
    sparkline,
)
from app.db import (
    BudgetSettings,
    get_budget_breaks,
    get_budget_ignored_categories,
    get_budget_series,
    get_budget_settings,
    get_hidden_categories,
    get_locale_pref,
    set_budget_ignored_categories,
    set_budget_settings,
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
templates.env.filters["sparkline"] = sparkline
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


def _parse_date(raw: str) -> date | None:
    clean = raw.strip()
    if not clean:
        return None
    try:
        return date.fromisoformat(clean)
    except ValueError:
        return None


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


@dataclass(frozen=True)
class BudgetInputs:
    txns: list[Txn]
    hidden: list[str]
    ignored: list[str]
    settings: BudgetSettings


def _budget_inputs(apply_until: bool = True) -> BudgetInputs:
    settings = get_budget_settings(APP_DB)
    hidden = get_hidden_categories(APP_DB)
    ignored = get_budget_ignored_categories(APP_DB)
    txns = load_txns(
        RECORDS_PARQUET,
        hidden,
        ignored,
        settings.until if apply_until else None,
    )
    return BudgetInputs(txns, hidden, ignored, settings)


def _budget_view(
    decision: tuple[str, Action, str] | None = None,
) -> tuple[BudgetView, str | None]:
    """Build the budget view, optionally applying one (key, action, note) first."""
    today = date.today()
    try:
        inputs = _budget_inputs()
        if decision is not None:
            key, action, note = decision
            apply_decision(
                APP_DB, inputs.txns, key, action, note, today, inputs.settings
            )
        view = build_budget_view(
            inputs.txns,
            get_budget_series(APP_DB),
            get_budget_breaks(APP_DB),
            today,
            inputs.settings,
        )
        return view, None
    except (duckdb.Error, OSError) as exc:
        return empty_budget_view(), _("Query failed: %(error)s") % {"error": exc}


@app.get("/budget", response_class=HTMLResponse)
def budget_page(request: Request, user: CurrentUser) -> HTMLResponse:
    view, error = _budget_view()
    return templates.TemplateResponse(
        request=request,
        name="budget.html",
        context={**view, "user": user, "active_nav": "budget", "error": error},
    )


@app.post("/budget/decision", response_class=HTMLResponse)
def budget_decision(
    request: Request,
    user: AdminUser,
    key: Annotated[str, Form()],
    action: Annotated[Action, Form()],
    note: Annotated[str, Form()] = "",
) -> HTMLResponse:
    view, error = _budget_view((key, action, note))
    return templates.TemplateResponse(
        request=request,
        name="partials/budget_review.html",
        context={**view, "user": user, "review_error": error},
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


ADMIN_TABS = ("data", "categories", "recurring", "diagnostics")


def _admin_context(
    user: User,
    message: str | None,
    error: str | None,
    hidden_message: str | None = None,
    budget_message: str | None = None,
    ignored_message: str | None = None,
    tab: str = "data",
) -> dict[str, object]:
    active_tab = tab if tab in ADMIN_TABS else "data"
    context: dict[str, object] = {
        "user": user,
        "active_nav": "admin",
        "active_tab": active_tab,
        "message": message,
        "error": error,
        "hidden_message": hidden_message,
        "budget_message": budget_message,
        "ignored_message": ignored_message,
    }
    if active_tab == "categories":
        context["all_categories"] = list_categories(RECORDS_PARQUET)
        context["hidden_categories"] = set(get_hidden_categories(APP_DB))
        context["budget_ignored"] = set(get_budget_ignored_categories(APP_DB))
    elif active_tab == "recurring":
        settings = get_budget_settings(APP_DB)
        view, review_error = _budget_view()
        context.update(view)
        context["review_error"] = review_error
        context["budget_until"] = settings.until.isoformat() if settings.until else ""
        context["budget_grace_cycles"] = settings.grace_cycles
    return context


@app.get("/admin", response_class=HTMLResponse)
def admin_page(
    request: Request,
    user: AdminUser,
    tab: Annotated[str, Query()] = "data",
    hidden_saved: Annotated[bool, Query()] = False,
    budget_saved: Annotated[bool, Query()] = False,
    ignored_saved: Annotated[bool, Query()] = False,
) -> HTMLResponse:
    hidden_message = _("Hidden categories saved.") if hidden_saved else None
    budget_message = _("Budget settings saved.") if budget_saved else None
    ignored_message = _("Budget-ignored categories saved.") if ignored_saved else None
    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context=_admin_context(
            user, None, None, hidden_message, budget_message, ignored_message, tab
        ),
    )


@app.post("/admin/hidden-categories")
def update_hidden_categories(
    user: AdminUser,
    hidden_categories: Annotated[list[str] | None, Form()] = None,
) -> RedirectResponse:
    _ = user
    set_hidden_categories(APP_DB, hidden_categories or [])
    return RedirectResponse(
        url="/admin?tab=categories&hidden_saved=1",
        status_code=303,
    )


@app.post("/admin/budget-settings")
def update_budget_settings(
    user: AdminUser,
    until: Annotated[str, Form()] = "",
    grace_cycles: Annotated[int, Form(ge=1, le=12)] = 1,
) -> RedirectResponse:
    _ = user
    set_budget_settings(APP_DB, _parse_date(until), grace_cycles)
    return RedirectResponse(
        url="/admin?tab=recurring&budget_saved=1",
        status_code=303,
    )


@app.post("/admin/budget-ignored-categories")
def update_budget_ignored_categories(
    user: AdminUser,
    ignored_categories: Annotated[list[str] | None, Form()] = None,
) -> RedirectResponse:
    _ = user
    set_budget_ignored_categories(APP_DB, ignored_categories or [])
    return RedirectResponse(
        url="/admin?tab=categories&ignored_saved=1",
        status_code=303,
    )


@app.get("/admin/budget-debug", response_class=HTMLResponse)
def budget_debug_report(
    request: Request,
    user: AdminUser,
    q: Annotated[str | None, Query()] = None,
    recent: Annotated[Literal["income", "expense"] | None, Query()] = None,
) -> HTMLResponse:
    _ = user
    today = date.today()
    try:
        if recent is not None:
            # Show rows beyond the cutoff too, so renamed or late rows are visible.
            inputs = _budget_inputs(apply_until=False)
            report = recent_report(inputs.txns, recent, inputs.settings)
        elif q and len(q.strip()) >= 2:
            inputs = _budget_inputs()
            report = explain(
                inputs.txns,
                q,
                today,
                inputs.hidden,
                inputs.ignored,
                inputs.settings,
            )
        else:
            report = "Type at least 2 characters."
    except (duckdb.Error, OSError) as exc:
        report = f"Query failed: {exc}"
    return templates.TemplateResponse(
        request=request,
        name="partials/budget_debug_result.html",
        context={"report": report},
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
