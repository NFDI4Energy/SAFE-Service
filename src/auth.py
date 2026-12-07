"""
NFDI AAI (RegApp IAM) federated login via OpenID Connect.

Uses the standard authorization code flow (confidential client) with PKCE.
Docs: https://doc.nfdi-aai.de/

Configuration is read from environment variables (or a `.env` file in the
project root, see `.env.example`). Never commit the real client secret.

    OIDC_ENABLED          "true" to require login (default: true if OIDC_CLIENT_ID is set)
    OIDC_CLIENT_ID        client ID issued by the NFDI AAI / RegApp team
    OIDC_CLIENT_SECRET    client secret issued by the NFDI AAI / RegApp team
    OIDC_DISCOVERY_URL    OP discovery document
                          (default: https://regapp.nfdi-aai.de/oidc/realms/nfdi/.well-known/openid-configuration)
    OIDC_REDIRECT_URI     callback URL registered with the OP
                          (default: derived from the request, e.g. http://localhost:8000/auth/callback)
    OIDC_SCOPES           requested scopes (default: "openid profile email")
    OIDC_USE_PKCE         "false" to disable PKCE (default: true)
    OIDC_POST_LOGOUT_REDIRECT_URI  where the OP sends the user after logout (default: app root)
    SESSION_SECRET_KEY    secret used to sign the session cookie (required in production)
    SESSION_HTTPS_ONLY    "true" to mark the session cookie Secure (use behind HTTPS)
"""

import logging
import os
import secrets
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DISCOVERY_URL = "https://regapp.nfdi-aai.de/oidc/realms/nfdi/.well-known/openid-configuration"


def _load_dotenv() -> None:
    """Load KEY=VALUE pairs from <project>/.env without overriding real env vars."""
    env_file = _PROJECT_ROOT / ".env"
    if not env_file.is_file():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def _env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


_load_dotenv()

CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET", "").strip()
DISCOVERY_URL = os.environ.get("OIDC_DISCOVERY_URL", "").strip() or DEFAULT_DISCOVERY_URL
REDIRECT_URI = os.environ.get("OIDC_REDIRECT_URI", "").strip() or None
SCOPES = os.environ.get("OIDC_SCOPES", "").strip() or "openid profile email"
POST_LOGOUT_REDIRECT_URI = os.environ.get("OIDC_POST_LOGOUT_REDIRECT_URI", "").strip() or None
AUTH_ENABLED = _env_bool("OIDC_ENABLED", default=bool(CLIENT_ID))
SESSION_SECRET_KEY = os.environ.get("SESSION_SECRET_KEY", "").strip()
SESSION_HTTPS_ONLY = _env_bool("SESSION_HTTPS_ONLY", default=False)
USE_PKCE = _env_bool("OIDC_USE_PKCE", default=True)

# Paths reachable without a session (login flow itself, health/status).
_PUBLIC_PREFIXES = ("/auth/",)
_PUBLIC_PATHS = {"/auth", "/favicon.ico"}

router = APIRouter(prefix="/auth", tags=["auth"])
_oauth = None


def _get_oauth():
    """Lazily create the Authlib OAuth registry (only needed when auth is enabled)."""
    global _oauth
    if _oauth is None:
        from authlib.integrations.starlette_client import OAuth

        _oauth = OAuth()
        client_kwargs = {"scope": SCOPES}
        if USE_PKCE:
            client_kwargs["code_challenge_method"] = "S256"
        _oauth.register(
            name="nfdi",
            client_id=CLIENT_ID,
            client_secret=CLIENT_SECRET,
            server_metadata_url=DISCOVERY_URL,
            client_kwargs=client_kwargs,
        )
    return _oauth.nfdi


def _redirect_uri(request: Request) -> str:
    return REDIRECT_URI or str(request.url_for("auth_callback"))


def _safe_next(target: Optional[str]) -> str:
    """Only allow relative, same-site redirect targets."""
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return "/"


def current_user(request: Request) -> Optional[dict]:
    return request.session.get("user")


@router.get("/login", name="auth_login")
async def auth_login(request: Request, next: Optional[str] = None):
    """Start the OIDC authorization code flow at the NFDI AAI (RegApp)."""
    if not AUTH_ENABLED:
        return RedirectResponse(url=_safe_next(next))
    request.session["post_login_redirect"] = _safe_next(next)
    client = _get_oauth()
    redirect_uri = _redirect_uri(request)
    logger.info("OIDC login: redirect_uri=%s scope=%s pkce=%s", redirect_uri, SCOPES, USE_PKCE)
    return await client.authorize_redirect(request, redirect_uri)


@router.get("/callback", name="auth_callback")
async def auth_callback(request: Request):
    """OIDC redirect URI: exchange the code for tokens and store the user in the session."""
    if not AUTH_ENABLED:
        return RedirectResponse(url="/")
    client = _get_oauth()
    try:
        token = await client.authorize_access_token(request)
    except Exception as e:  # authlib raises OAuthError / MismatchingStateError etc.
        logger.warning("OIDC callback failed: %s", e)
        return JSONResponse(status_code=401, content={"detail": f"Login failed: {e}"})

    userinfo = token.get("userinfo") or {}
    if not userinfo:
        try:
            userinfo = await client.userinfo(token=token)
        except Exception as e:
            logger.warning("Fetching userinfo failed: %s", e)
            userinfo = {}

    # Keep the session cookie small: store only selected claims + id_token for logout.
    request.session["user"] = {
        k: userinfo.get(k)
        for k in (
            "sub",
            "name",
            "given_name",
            "family_name",
            "preferred_username",
            "email",
            "eduperson_principal_name",
            "eduperson_entitlement",
        )
        if userinfo.get(k) is not None
    }
    if token.get("id_token"):
        request.session["id_token"] = token["id_token"]
    target = request.session.pop("post_login_redirect", "/")
    return RedirectResponse(url=_safe_next(target))


@router.get("/logout", name="auth_logout")
async def auth_logout(request: Request):
    """Clear the local session and end the session at the OP (RP-initiated logout)."""
    id_token = request.session.get("id_token")
    request.session.clear()
    if not AUTH_ENABLED:
        return RedirectResponse(url="/")
    post_logout = POST_LOGOUT_REDIRECT_URI or str(request.base_url)
    try:
        client = _get_oauth()
        metadata = await client.load_server_metadata()
        end_session = metadata.get("end_session_endpoint")
    except Exception as e:
        logger.warning("Could not load OP metadata for logout: %s", e)
        end_session = None
    if not end_session:
        return RedirectResponse(url="/")
    params = {"client_id": CLIENT_ID, "post_logout_redirect_uri": post_logout}
    if id_token:
        params["id_token_hint"] = id_token
    return RedirectResponse(url=f"{end_session}?{urlencode(params)}")


@router.get("/me")
async def auth_me(request: Request):
    """Return login state for the UI."""
    user = current_user(request)
    return {"auth_enabled": AUTH_ENABLED, "authenticated": bool(user) or not AUTH_ENABLED, "user": user}


def _is_public(path: str) -> bool:
    return path in _PUBLIC_PATHS or any(path.startswith(p) for p in _PUBLIC_PREFIXES)


def setup_auth(app: FastAPI) -> None:
    """Register login routes, the login-required guard and the session middleware."""
    if AUTH_ENABLED and not (CLIENT_ID and CLIENT_SECRET):
        raise RuntimeError(
            "OIDC is enabled but OIDC_CLIENT_ID / OIDC_CLIENT_SECRET are not set. "
            "Copy .env.example to .env and fill in the credentials from the NFDI AAI team, "
            "or set OIDC_ENABLED=false for local development without login."
        )

    session_key = SESSION_SECRET_KEY
    if not session_key:
        session_key = secrets.token_urlsafe(32)
        if AUTH_ENABLED:
            logger.warning(
                "SESSION_SECRET_KEY not set; using a random key. Sessions will not survive restarts."
            )

    app.include_router(router)

    # If the registered redirect URI is not /auth/callback (e.g. http://127.0.0.1:8000/ui/index.html),
    # handle the OP's redirect (?code=...&state=... or ?error=...) on that path too.
    custom_callback_path = urlparse(REDIRECT_URI).path if REDIRECT_URI else None
    if custom_callback_path == "/auth/callback":
        custom_callback_path = None

    @app.middleware("http")
    async def _require_login(request: Request, call_next):
        if (
            AUTH_ENABLED
            and custom_callback_path
            and request.url.path == custom_callback_path
            and "state" in request.query_params
            and ("code" in request.query_params or "error" in request.query_params)
        ):
            return await auth_callback(request)
        if not AUTH_ENABLED or _is_public(request.url.path) or request.session.get("user"):
            return await call_next(request)
        if request.url.path.startswith("/api/"):
            return JSONResponse(status_code=401, content={"detail": "Not authenticated", "login_url": "/auth/login"})
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(url="/auth/login?" + urlencode({"next": target}))

    # Added last so it runs first (outermost) and request.session is available above.
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_key,
        session_cookie="safe_session",
        same_site="lax",
        https_only=SESSION_HTTPS_ONLY,
        max_age=8 * 60 * 60,
    )

    if AUTH_ENABLED:
        logger.info("NFDI AAI OIDC login enabled (discovery: %s)", DISCOVERY_URL)
    else:
        logger.info("OIDC login disabled (OIDC_ENABLED=false or no OIDC_CLIENT_ID)")

