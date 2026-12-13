import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, cast

import jwt
from fastapi import Depends, HTTPException, Request, status


@dataclass(frozen=True)
class User:
    user_id: str
    email: str | None
    display_name: str
    groups: tuple[str, ...]
    is_admin: bool


def auth_mode() -> str:
    return os.getenv("AUTH_MODE", "oidc_cookie").strip().lower()


def is_dev_mode() -> bool:
    return auth_mode() == "dev"


def admin_group_name() -> str:
    return os.getenv("ADMIN_GROUP", "mesange-admins").strip()


@lru_cache(maxsize=2)
def _jwk_client(jwks_url: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=300)


def _extract_id_token(request: Request) -> str | None:
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip() or None

    cookie_name = os.getenv("OIDC_ID_TOKEN_COOKIE", "mesange-id-token").strip()
    if cookie_name and cookie_name in request.cookies:
        return request.cookies[cookie_name]
    for name, value in request.cookies.items():
        if name.startswith("IdToken-") and value:
            return value
    return None


def _decode_oidc_jwt(token: str) -> Mapping[str, object] | None:
    jwks_url = os.getenv("OIDC_JWKS_URL", "").strip()
    issuer = os.getenv("OIDC_ISSUER", "").strip() or None
    audience = os.getenv("OIDC_AUDIENCE", "").strip() or None

    try:
        if jwks_url:
            signing_key = _jwk_client(jwks_url).get_signing_key_from_jwt(token)
            return jwt.decode(
                token,
                signing_key,
                algorithms=["RS256", "ES256", "PS256"],
                issuer=issuer,
                audience=audience,
                options={"verify_aud": bool(audience)},
            )
        return jwt.decode(
            token,
            options={"verify_signature": False, "verify_exp": True},
        )
    except jwt.PyJWTError:
        return None


def _parse_groups(raw_groups: object) -> tuple[str, ...]:
    if isinstance(raw_groups, str):
        return tuple(g.strip() for g in raw_groups.split(",") if g.strip())
    if isinstance(raw_groups, (list, tuple)):
        items = cast("Iterable[object]", raw_groups)
        return tuple(str(g).strip() for g in items if str(g).strip())
    return ()


def resolve_user_from_request(request: Request) -> User | None:
    admin_group = admin_group_name()

    if is_dev_mode():
        email = os.getenv("DEV_USER_EMAIL", "david@local").strip()
        display_name = os.getenv("DEV_USER_NAME", "David (Dev)").strip()
        groups = _parse_groups(
            os.getenv("DEV_USER_GROUPS", f"{admin_group},mesange-users")
        )
        return User(
            user_id=email.lower(),
            email=email,
            display_name=display_name or email,
            groups=groups,
            is_admin=bool(admin_group and admin_group in groups),
        )

    token = _extract_id_token(request)
    if not token:
        return None

    payload = _decode_oidc_jwt(token)
    if not payload:
        return None

    email = str(payload.get("email") or "").strip() or None
    preferred = str(payload.get("preferred_username") or "").strip() or None
    sub = str(payload.get("sub") or "").strip() or None
    user_id = (email or preferred or sub or "").lower()
    if not user_id:
        return None

    display_name = str(payload.get("name") or preferred or email or user_id).strip()
    groups = _parse_groups(payload.get("groups"))

    return User(
        user_id=user_id,
        email=email,
        display_name=display_name,
        groups=groups,
        is_admin=bool(admin_group and admin_group in groups),
    )


def get_current_user(request: Request) -> User:
    user: User | None = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def require_admin(user: CurrentUser) -> User:
    if not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator access required",
        )
    return user


AdminUser = Annotated[User, Depends(require_admin)]
