"""Microsoft 365 mail access for incoming email accounts.

Microsoft has disabled basic authentication (password) for IMAP on Exchange
Online, so a Microsoft 365 account does not sign in with a password.

Default: delegated OAuth 2.0. An admin clicks Sign in with Microsoft, consents
in the browser, and this app stores a refresh token. Access tokens are
refreshed automatically and IMAP signs in with XOAUTH2. The Azure app is
multi-tenant: its client ID and secret come from the server (environment or
the super admin console), with an optional per-account override.

Alternative: app-only client credentials (tenant ID, client ID and client
secret all filled in). That suits shared mailboxes, which cannot complete an
interactive sign-in. It uses the Office 365 Exchange Online application
permission IMAP.AccessAsApp.

A mailbox saved the old way (email + password, no app and no refresh token),
or one whose refresh token Microsoft has revoked, is left in a "Reconnect
with Microsoft" state. Polling skips it instead of trying the password.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

MS365_PROTOCOL = "microsoft365"
MS365_IMAP_HOST = "outlook.office365.com"
MS365_IMAP_PORT = 993
MS365_SMTP_HOST = "smtp.office365.com"
MS365_SMTP_PORT = 587
# App-only (client credentials) scope. Maps to IMAP.AccessAsApp.
MS365_SCOPE = "https://outlook.office365.com/.default"
# Delegated IMAP scope on the Microsoft identity platform (v2).
# The permission name in the Azure portal is IMAP.AccessAsUser.All under
# Office 365 Exchange Online. POP is not used for Microsoft 365 accounts.
MS365_DELEGATED_IMAP_SCOPE = "https://outlook.office.com/IMAP.AccessAsUser.All"
MS365_DELEGATED_SCOPES = (
    "openid",
    "email",
    "offline_access",
    MS365_DELEGATED_IMAP_SCOPE,
)
MS_LOGIN_HOST = "https://login.microsoftonline.com"
OAUTH_CALLBACK_PATH = "/web/admin/email-accounts/microsoft/callback"
_PENDING_TTL_SECONDS = 15 * 60
_FERNET_SALT = b":ms365-oauth-v1"

_PROTOCOL_ALIASES = {
    "microsoft365": MS365_PROTOCOL,
    "microsoft 365": MS365_PROTOCOL,
    "office365": MS365_PROTOCOL,
    "365": MS365_PROTOCOL,
    "m365": MS365_PROTOCOL,
}

# (tenant, client_id, secret) -> (token, expires_at) for app-only tokens.
_token_cache: dict[tuple[str, str, str], tuple[str, float]] = {}
# sha256(refresh_token) -> (access_token, expires_at, client_id)
_delegated_cache: dict[str, tuple[str, float, str]] = {}


class Microsoft365AuthError(Exception):
    """Raised when Microsoft will not issue a token or the settings are incomplete."""


class Microsoft365ReconnectRequired(Microsoft365AuthError):
    """The mailbox has no usable grant. An admin must sign in with Microsoft again."""


RECONNECT_MESSAGE = (
    "Reconnect with Microsoft. This mailbox has no usable Microsoft 365 sign-in "
    "(the password can no longer be used, or the previous consent expired or was revoked). "
    "Open Email Accounts and choose Reconnect with Microsoft."
)

APP_NOT_CONFIGURED_MESSAGE = (
    "Microsoft sign-in is not set up on this server yet. A super admin needs to register "
    "an Azure app and save its Application (client) ID and client secret on the Super Admin "
    "console, or set MS365_OAUTH_CLIENT_ID and MS365_OAUTH_CLIENT_SECRET. "
    "A company can instead fill in its own Azure app on this account, or use "
    "Azure app-only sign-in (tenant ID, client ID and client secret) for a shared mailbox."
)


def normalize_protocol(protocol: Optional[str]) -> str:
    """Return the stored protocol name: imap, pop3, gmail or microsoft365."""
    value = (protocol or "imap").strip().lower()
    if value in _PROTOCOL_ALIASES:
        return _PROTOCOL_ALIASES[value]
    if value in ("pop3", "pop"):
        return "pop3"
    if value == "gmail":
        return "gmail"
    return "imap"


def is_microsoft365(protocol: Optional[str]) -> bool:
    return normalize_protocol(protocol) == MS365_PROTOCOL


def uses_azure_app_signin(protocol: Optional[str], tenant_id: Optional[str], client_id: Optional[str],
                         client_secret: Optional[str]) -> bool:
    """App-only OAuth is used when all three Azure fields are filled in."""
    return is_microsoft365(protocol) and bool(
        (tenant_id or "").strip() and (client_id or "").strip() and (client_secret or "")
    )


def auth_mode(account) -> str:
    """How this account signs in: delegated, app_only, reconnect, or other.

    Delegated (a stored refresh token that has not been marked broken) wins
    over app-only. App-only is the tenant/client/secret alternative. Anything
    else Microsoft 365 — including a mailbox saved with only a password —
    needs an admin to reconnect.
    """
    protocol = getattr(account, "protocol", None)
    if not is_microsoft365(protocol):
        return "other"
    if getattr(account, "ms365_refresh_token", None) and not getattr(account, "ms365_needs_reconnect", False):
        return "delegated"
    if uses_azure_app_signin(
        protocol,
        getattr(account, "ms365_tenant_id", None),
        getattr(account, "ms365_client_id", None),
        getattr(account, "ms365_client_secret", None),
    ):
        return "app_only"
    return "reconnect"


def _fernet():
    """Fernet keyed from SECRET_KEY, same construction as MeshCentral secrets, own salt."""
    from cryptography.fernet import Fernet

    from app.core.config import get_settings

    raw_secret = (get_settings().secret_key or "change-me-in-production").encode("utf-8")
    digest = hashlib.sha256(raw_secret + _FERNET_SALT).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_refresh_token(plaintext: Optional[str]) -> Optional[str]:
    """Encrypt a refresh token for storage. Empty in, None out."""
    if not plaintext:
        return None
    cleaned = plaintext.strip()
    if not cleaned:
        return None
    return _fernet().encrypt(cleaned.encode("utf-8")).decode("ascii")


def decrypt_refresh_token(ciphertext: Optional[str]) -> Optional[str]:
    """Decrypt a stored refresh token. None if it is missing or the key changed."""
    if not ciphertext:
        return None
    from cryptography.fernet import InvalidToken

    try:
        return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, TypeError):
        return None


def imap_login_args(account) -> dict:
    """Keyword arguments for login_imap_for_account from a stored account."""
    mode = auth_mode(account)
    refresh = decrypt_refresh_token(getattr(account, "ms365_refresh_token", None)) if mode == "delegated" else None
    return {
        "tenant_id": getattr(account, "ms365_tenant_id", None),
        "client_id": getattr(account, "ms365_client_id", None),
        "client_secret": getattr(account, "ms365_client_secret", None),
        "refresh_token": refresh,
        "needs_reconnect": mode == "reconnect",
        "oauth_client_id": getattr(account, "ms365_oauth_client_id", None),
        "oauth_client_secret": getattr(account, "ms365_oauth_client_secret", None),
        "oauth_tenant_id": getattr(account, "ms365_oauth_tenant_id", None),
    }


def _post_form(url: str, fields: dict, timeout: float) -> dict:
    body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        detail = ""
        error_code = ""
        try:
            err = json.loads(e.read().decode("utf-8", "replace"))
            error_code = err.get("error") or ""
            detail = err.get("error_description") or error_code
        except Exception:
            pass
        detail = (detail or "").split("\r\n")[0].split("\n")[0][:300]
        exc = Microsoft365AuthError(
            f"Microsoft rejected the sign-in (HTTP {e.code})" + (f": {detail}" if detail else "")
        )
        exc.error_code = error_code  # type: ignore[attr-defined]
        exc.error_description = detail  # type: ignore[attr-defined]
        raise exc from None
    except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
        raise Microsoft365AuthError(f"Could not reach Microsoft sign-in ({MS_LOGIN_HOST}): {e}") from None
    except ValueError:
        raise Microsoft365AuthError("Microsoft sign-in returned an unreadable response") from None


def _is_reconnect_failure(exc: Microsoft365AuthError) -> bool:
    code = (getattr(exc, "error_code", "") or "").lower()
    if code in {"invalid_grant", "interaction_required", "consent_required", "login_required"}:
        return True
    text = (getattr(exc, "error_description", "") or str(exc)).lower()
    return any(marker in text for marker in (
        "aadsts700082",  # refresh token expired
        "aadsts50173",   # grant revoked (password / session change)
        "aadsts700084",  # refresh token redeemed, replay
        "aadsts65001",   # consent missing or revoked
        "aadsts70008",   # authorization code / refresh expired
        "aadsts50076", "aadsts50079",  # interaction required
    ))


def get_access_token(tenant_id: str, client_id: str, client_secret: str, timeout: float = 15.0) -> str:
    """Get an app-only access token for Exchange Online (client credentials)."""
    tenant_id = (tenant_id or "").strip()
    client_id = (client_id or "").strip()
    client_secret = client_secret or ""
    missing = [
        label for label, value in (
            ("Directory (tenant) ID", tenant_id),
            ("Application (client) ID", client_id),
            ("Client secret", client_secret),
        ) if not value
    ]
    if missing:
        raise Microsoft365AuthError("Microsoft 365 settings are missing: " + ", ".join(missing))

    key = (tenant_id, client_id, client_secret)
    cached = _token_cache.get(key)
    if cached and cached[1] > time.time() + 60:
        return cached[0]

    url = f"{MS_LOGIN_HOST}/{urllib.parse.quote(tenant_id, safe='')}/oauth2/v2.0/token"
    payload = _post_form(url, {
        "client_id": client_id,
        "client_secret": client_secret,
        "scope": MS365_SCOPE,
        "grant_type": "client_credentials",
    }, timeout)
    token = payload.get("access_token")
    if not token:
        raise Microsoft365AuthError("Microsoft sign-in did not return an access token")
    try:
        expires_in = int(payload.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600
    _token_cache[key] = (token, time.time() + expires_in)
    return token


def xoauth2_string(username: str, access_token: str) -> bytes:
    """SASL XOAUTH2 initial response (imaplib base64-encodes it)."""
    return f"user={username}\x01auth=Bearer {access_token}\x01\x01".encode()


def imap_xoauth2_login(mail, username: str, access_token: str, *, delegated: bool = False) -> None:
    """Log an open IMAP connection in with XOAUTH2."""
    try:
        mail.authenticate("XOAUTH2", lambda _challenge: xoauth2_string(username, access_token))
    except Exception as e:
        if delegated:
            hint = (
                "Check that IMAP is enabled for this mailbox "
                "(Microsoft 365 admin center → user → Mail → Manage email apps → IMAP)."
            )
        else:
            hint = (
                "Check that IMAP is enabled for the mailbox, that the app has the "
                "IMAP.AccessAsApp permission with admin consent, and that the app's "
                "service principal has access to this mailbox in Exchange Online."
            )
        raise Microsoft365AuthError(
            f"Microsoft 365 IMAP login failed for {username}: {e}. {hint}"
        ) from None


def imap_oauth_login(mail, username: str, tenant_id: str, client_id: str, client_secret: str) -> None:
    """Log an open IMAP connection in to a Microsoft 365 mailbox with app-only XOAUTH2."""
    token = get_access_token(tenant_id, client_id, client_secret)
    imap_xoauth2_login(mail, username, token, delegated=False)


def refresh_delegated_access_token(refresh_token: str, client_id: str, client_secret: str,
                                   tenant_id: str, token_state: Optional[dict] = None,
                                   timeout: float = 15.0) -> str:
    """Exchange a refresh token for an access token. Updates token_state if it rotates.

    Raises Microsoft365ReconnectRequired when the grant is expired or revoked.
    A bad client secret stays a Microsoft365AuthError so the account is not
    marked as needing a new consent when only the server app secret is wrong.
    """
    refresh_token = (refresh_token or "").strip()
    client_id = (client_id or "").strip()
    client_secret = client_secret or ""
    tenant_id = (tenant_id or "").strip() or "organizations"
    if not refresh_token or not client_id or not client_secret:
        raise Microsoft365ReconnectRequired(RECONNECT_MESSAGE)

    cache_key = hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()
    cached = _delegated_cache.get(cache_key)
    if cached and cached[2] == client_id and cached[1] > time.time() + 60:
        return cached[0]

    url = f"{MS_LOGIN_HOST}/{urllib.parse.quote(tenant_id, safe='')}/oauth2/v2.0/token"
    try:
        payload = _post_form(url, {
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "scope": " ".join(MS365_DELEGATED_SCOPES),
        }, timeout)
    except Microsoft365AuthError as e:
        if _is_reconnect_failure(e):
            raise Microsoft365ReconnectRequired(
                f"{RECONNECT_MESSAGE} (Microsoft said: {getattr(e, 'error_description', '') or e})"
            ) from None
        raise

    token = payload.get("access_token")
    if not token:
        raise Microsoft365AuthError("Microsoft sign-in did not return an access token")
    rotated = (payload.get("refresh_token") or "").strip()
    if rotated and rotated != refresh_token and token_state is not None:
        token_state["refresh_token"] = rotated
        # The new grant is the one to cache next time; drop the old entry.
        _delegated_cache.pop(cache_key, None)
        cache_key = hashlib.sha256(rotated.encode("utf-8")).hexdigest()
    try:
        expires_in = int(payload.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600
    _delegated_cache[cache_key] = (token, time.time() + expires_in, client_id)
    return token


def _delegated_client(oauth_client_id, oauth_client_secret, oauth_tenant_id):
    """Client id, secret and tenant for a refresh. Per-account override, else the server app."""
    cid = (oauth_client_id or "").strip()
    secret = oauth_client_secret or ""
    tenant = (oauth_tenant_id or "").strip() or "organizations"
    if cid and secret:
        return cid, secret, tenant
    resolved_id, resolved_secret, _authorize_tenant = resolve_delegated_app()
    return resolved_id, resolved_secret, tenant


def login_imap_for_account(mail, account_or_protocol, username: str, password: str,
                           tenant_id: Optional[str] = None, client_id: Optional[str] = None,
                           client_secret: Optional[str] = None, *,
                           refresh_token: Optional[str] = None,
                           needs_reconnect: bool = False,
                           access_token: Optional[str] = None,
                           token_state: Optional[dict] = None,
                           oauth_client_id: Optional[str] = None,
                           oauth_client_secret: Optional[str] = None,
                           oauth_tenant_id: Optional[str] = None) -> None:
    """Log in to IMAP the way this account's settings need.

    IMAP, POP and Gmail use the mailbox password. Microsoft 365 never does:
    a refresh token (delegated OAuth) or all three Azure app-only fields, and
    otherwise Microsoft365ReconnectRequired.
    """
    protocol = account_or_protocol
    if not is_microsoft365(protocol):
        mail.login(username, password)
        return

    if access_token:
        imap_xoauth2_login(mail, username, access_token, delegated=True)
        return

    if refresh_token and not needs_reconnect:
        cid, secret, tenant = _delegated_client(oauth_client_id, oauth_client_secret, oauth_tenant_id)
        token = refresh_delegated_access_token(refresh_token, cid, secret, tenant, token_state)
        imap_xoauth2_login(mail, username, token, delegated=True)
        return

    if uses_azure_app_signin(protocol, tenant_id, client_id, client_secret):
        imap_oauth_login(mail, username, tenant_id or "", client_id or "", client_secret or "")
        return

    raise Microsoft365ReconnectRequired(RECONNECT_MESSAGE)


GMAIL_IMAP_HOST = "imap.gmail.com"


def apply_provider_defaults(protocol: Optional[str], host: Optional[str], port: Optional[int],
                            use_ssl: bool, username: Optional[str], email_address: Optional[str]):
    """Fill in the server settings a provider always uses.

    Returns (protocol, host, port, use_ssl, username). IMAP and POP3 are left
    as the admin entered them. Gmail uses imap.gmail.com:993 SSL. Microsoft 365
    always uses outlook.office365.com:993 SSL, and its mailbox defaults to the
    account's email address.
    """
    protocol = normalize_protocol(protocol)
    host = (host or "").strip()
    username = (username or "").strip()
    if protocol == "gmail":
        host = host or GMAIL_IMAP_HOST
        if host == GMAIL_IMAP_HOST:
            port, use_ssl = 993, True
    elif protocol == MS365_PROTOCOL:
        host, port, use_ssl = MS365_IMAP_HOST, MS365_IMAP_PORT, True
        username = username or (email_address or "").strip()
    return protocol, host, int(port or 993), bool(use_ssl), username


# ---------------------------------------------------------------------------
# Server-wide Azure app (delegated, multi-tenant) and the browser sign-in
# ---------------------------------------------------------------------------

def oauth_redirect_uri() -> str:
    """The redirect URI this process will send to Microsoft. Register it exactly."""
    from app.core.config import get_settings

    settings = get_settings()
    explicit = (getattr(settings, "ms365_oauth_redirect_uri", "") or "").strip()
    if explicit:
        return explicit
    return settings.public_base_url.rstrip("/") + OAUTH_CALLBACK_PATH


def _server_settings_app() -> tuple[str, str]:
    from app.core import server_settings

    data = server_settings.read()
    client_id = (data.get("ms365_oauth_client_id") or "").strip()
    stored = data.get("ms365_oauth_client_secret") or ""
    secret = decrypt_refresh_token(stored) or ""
    # A secret typed straight into server_settings.json is not a Fernet token.
    if stored and not secret and not str(stored).startswith("gAAAA"):
        secret = str(stored)
    return client_id, secret


def resolve_delegated_app(client_id: Optional[str] = None, client_secret: Optional[str] = None,
                          tenant: Optional[str] = None) -> tuple[str, str, str]:
    """(client_id, client_secret, authorize_tenant).

    Per-account override when both id and secret are given, else the super
    admin console, else MS365_OAUTH_CLIENT_ID / MS365_OAUTH_CLIENT_SECRET.
    The authorize tenant is the override tenant, or "organizations" so any
    work or school tenant can consent.
    """
    from app.core.config import get_settings

    cid = (client_id or "").strip()
    secret = client_secret or ""
    authorize_tenant = (tenant or "").strip() or "organizations"
    if not (cid and secret):
        cid, secret = _server_settings_app()
    if not (cid and secret):
        settings = get_settings()
        cid = (getattr(settings, "ms365_oauth_client_id", "") or "").strip()
        secret = getattr(settings, "ms365_oauth_client_secret", "") or ""
    if not (cid and secret):
        raise Microsoft365AuthError(APP_NOT_CONFIGURED_MESSAGE)
    return cid, secret, authorize_tenant


def server_app_configured() -> bool:
    try:
        resolve_delegated_app()
    except Microsoft365AuthError:
        return False
    return True


def server_app_status() -> dict:
    """What the super admin console shows. Never includes the secret value."""
    from app.core.config import get_settings

    settings_id, settings_secret = _server_settings_app()
    env = get_settings()
    env_id = (getattr(env, "ms365_oauth_client_id", "") or "").strip()
    env_secret = bool(getattr(env, "ms365_oauth_client_secret", "") or "")
    if settings_id and settings_secret:
        source = "console"
        client_id = settings_id
    elif env_id and env_secret:
        source = "environment"
        client_id = env_id
    else:
        source = ""
        client_id = settings_id or env_id
    return {
        "configured": bool(source),
        "source": source,
        "client_id": client_id,
        "has_secret": bool(settings_secret or env_secret),
        "redirect_uri": oauth_redirect_uri(),
    }


def save_server_oauth_app(client_id: str, client_secret: Optional[str]) -> None:
    """Store the multi-tenant app on the super admin console.

    A blank secret keeps the secret already saved. A blank client ID clears both.
    The secret is encrypted the same way refresh tokens are.
    """
    from app.core import server_settings

    client_id = (client_id or "").strip()
    if not client_id:
        server_settings.update("ms365_oauth_client_id", "")
        server_settings.update("ms365_oauth_client_secret", "")
        return
    server_settings.update("ms365_oauth_client_id", client_id)
    if client_secret:
        encrypted = encrypt_refresh_token(client_secret)
        if encrypted:
            server_settings.update("ms365_oauth_client_secret", encrypted)


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorize_url(*, client_id: str, redirect_uri: str, state: str, code_challenge: str,
                        tenant: str = "organizations", login_hint: Optional[str] = None) -> str:
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": " ".join(MS365_DELEGATED_SCOPES),
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        # select_account lets the admin pick the mailbox. Microsoft still shows
        # the consent screen when this app has not been granted yet.
        "prompt": "select_account",
    }
    if login_hint:
        params["login_hint"] = login_hint
    tenant = (tenant or "").strip() or "organizations"
    query = urllib.parse.urlencode(params)
    return f"{MS_LOGIN_HOST}/{urllib.parse.quote(tenant, safe='')}/oauth2/v2.0/authorize?{query}"


async def start_oauth(db, pending: dict, *, client_id: str, client_secret: str, tenant: str,
                      login_hint: Optional[str] = None) -> tuple[str, str]:
    """Remember a sign-in in the database and return (authorize_url, state).

    The row is the shared store, so a callback still works if another process
    handles it. The payload (PKCE verifier and client secret) is encrypted.
    """
    from datetime import datetime, timedelta

    from sqlalchemy import delete as sa_delete

    from app.models.incoming_email_account import Ms365OAuthPending

    now = datetime.utcnow()
    await db.execute(sa_delete(Ms365OAuthPending).where(Ms365OAuthPending.expires_at < now))
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(32)
    stored = dict(pending)
    stored["verifier"] = verifier
    stored["client_id"] = client_id
    stored["client_secret"] = client_secret
    stored["tenant"] = (tenant or "").strip() or "organizations"
    payload = encrypt_refresh_token(json.dumps(stored))
    if not payload:
        raise Microsoft365AuthError("Could not store the Microsoft sign-in.")
    db.add(Ms365OAuthPending(
        state=state,
        expires_at=now + timedelta(seconds=_PENDING_TTL_SECONDS),
        payload=payload,
    ))
    await db.commit()
    url = build_authorize_url(
        client_id=client_id,
        redirect_uri=oauth_redirect_uri(),
        state=state,
        code_challenge=challenge,
        tenant=stored["tenant"],
        login_hint=login_hint,
    )
    return url, state


async def take_pending(db, state: str) -> Optional[dict]:
    """Return and delete a sign-in. None if it is missing, unreadable, or expired."""
    from datetime import datetime

    from app.models.incoming_email_account import Ms365OAuthPending

    state = (state or "").strip()
    if not state:
        return None
    row = await db.get(Ms365OAuthPending, state)
    if row is None:
        return None
    await db.delete(row)
    await db.commit()
    if row.expires_at < datetime.utcnow():
        return None
    raw = decrypt_refresh_token(row.payload)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _id_token_claims(id_token: str) -> dict:
    """Read the payload of an id_token Microsoft just returned over HTTPS."""
    try:
        parts = (id_token or "").split(".")
        if len(parts) < 2:
            return {}
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        return json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, json.JSONDecodeError, TypeError):
        return {}


def exchange_authorization_code(*, tenant: str, client_id: str, client_secret: str, code: str,
                                redirect_uri: str, code_verifier: str, timeout: float = 15.0) -> dict:
    """Redeem an authorization code. Returns tokens and the signed-in identity."""
    tenant = (tenant or "").strip() or "organizations"
    url = f"{MS_LOGIN_HOST}/{urllib.parse.quote(tenant, safe='')}/oauth2/v2.0/token"
    payload = _post_form(url, {
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
        "scope": " ".join(MS365_DELEGATED_SCOPES),
    }, timeout)
    access = payload.get("access_token")
    refresh = (payload.get("refresh_token") or "").strip()
    if not access:
        raise Microsoft365AuthError("Microsoft sign-in did not return an access token")
    if not refresh:
        raise Microsoft365AuthError(
            "Microsoft did not return a refresh token. The Azure app's sign-in must include "
            "offline_access, and the admin must consent. Try Sign in with Microsoft again."
        )
    claims = _id_token_claims(payload.get("id_token") or "")
    email = ""
    for key in ("email", "preferred_username", "upn"):
        value = (claims.get(key) or "").strip()
        if value and "@" in value:
            email = value
            break
    return {
        "access_token": access,
        "refresh_token": refresh,
        "expires_in": payload.get("expires_in") or 3600,
        "tenant_id": (claims.get("tid") or "").strip(),
        "email": email,
        "preferred_username": (claims.get("preferred_username") or "").strip(),
        "upn": (claims.get("upn") or "").strip(),
    }


def mailbox_matches(mailbox: str, tokens: dict) -> bool:
    """True when the Microsoft account that consented is the mailbox we will poll."""
    want = (mailbox or "").strip().casefold()
    if not want:
        return False
    for key in ("email", "preferred_username", "upn"):
        got = (tokens.get(key) or "").strip().casefold()
        if got and got == want:
            return True
    return False
