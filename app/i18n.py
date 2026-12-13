from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path

from babel.support import NullTranslations, Translations
from fastapi import Request

SUPPORTED_LOCALES = ("en_CA", "fr_CA")
DEFAULT_LOCALE = "en_CA"
TRANSLATIONS_DIR = Path(__file__).parent / "translations"

current_locale: ContextVar[str] = ContextVar("current_locale", default=DEFAULT_LOCALE)


def parse_accept_language(header: str | None) -> str:
    if not header:
        return DEFAULT_LOCALE

    candidates: list[tuple[float, str]] = []
    for raw_part in header.split(","):
        part = raw_part.strip()
        if not part:
            continue
        lang, *params = [p.strip() for p in part.split(";")]
        q = 1.0
        for param in params:
            if param.startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 0.0
        candidates.append((q, lang.lower()))

    candidates.sort(key=lambda item: item[0], reverse=True)

    for q, lang in candidates:
        if q <= 0:
            continue
        if lang in ("fr-ca", "fr_ca") or lang.startswith("fr"):
            return "fr_CA"
        if lang in ("en-ca", "en_ca") or lang.startswith("en"):
            return "en_CA"

    return DEFAULT_LOCALE


def resolve_locale(request: Request, user_pref: str | None = None) -> str:
    if user_pref in SUPPORTED_LOCALES:
        return user_pref
    return parse_accept_language(request.headers.get("accept-language"))


@lru_cache(maxsize=8)
def get_translations(locale: str) -> Translations | NullTranslations:
    if locale not in SUPPORTED_LOCALES or not TRANSLATIONS_DIR.exists():
        return NullTranslations()
    return Translations.load(dirname=str(TRANSLATIONS_DIR), locales=[locale])


def gettext(message: str) -> str:
    return get_translations(current_locale.get()).gettext(message)


def ngettext(singular: str, plural: str, n: int) -> str:
    return get_translations(current_locale.get()).ngettext(singular, plural, n)


def html_lang() -> str:
    return "fr-CA" if current_locale.get() == "fr_CA" else "en-CA"
