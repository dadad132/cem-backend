"""Microsoft 365 mail access for incoming email accounts.

A Microsoft 365 account signs in like the IMAP/POP accounts: with the
mailbox email address and password over IMAP on outlook.office365.com:993.

Only if the optional Azure app details (tenant ID, client ID and client
secret) are all filled in, it signs in with OAuth2 instead, for mailboxes
where Microsoft has turned password sign-in off:

1. The app asks the Microsoft identity platform for an access token using
   the client credentials flow (tenant ID, client ID, client secret from an
   Azure app registration).
2. It logs in to IMAP on outlook.office365.com with that token (XOAUTH2).

The token uses the https://outlook.office365.com/.default scope, which maps
to the "Office 365 Exchange Online" application permission IMAP.AccessAsApp.
"""
from __future__ import annotations

import json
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
MS365_SCOPE = "https://outlook.office365.com/.default"
MS_LOGIN_HOST = "https://login.microsoftonline.com"

_PROTOCOL_ALIASES = {
    "microsoft365": MS365_PROTOCOL,
    "microsoft 365": MS365_PROTOCOL,
    "office365": MS365_PROTOCOL,
    "365": MS365_PROTOCOL,
    "m365": MS365_PROTOCOL,
}

# (tenant, client_id, secret) -> (token, expires_at)
_token_cache: dict[tuple[str, str, str], tuple[str, float]] = {}


class Microsoft365AuthError(Exception):
    """Raised when Microsoft will not issue a token or the settings are incomplete."""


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
    body = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "scope": MS365_SCOPE,
        "grant_type": "client_credentials",
    }).encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            err = json.loads(e.read().decode("utf-8", "replace"))
            detail = err.get("error_description") or err.get("error") or ""
        except Exception:
            pass
        # Microsoft's descriptions start with a code such as AADSTS7000215
        detail = (detail or "").split("\r\n")[0].split("\n")[0][:300]
        raise Microsoft365AuthError(
            f"Microsoft rejected the app sign-in (HTTP {e.code})" + (f": {detail}" if detail else "")
        ) from None
    except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
        raise Microsoft365AuthError(f"Could not reach Microsoft sign-in ({MS_LOGIN_HOST}): {e}") from None
    except ValueError:
        raise Microsoft365AuthError("Microsoft sign-in returned an unreadable response") from None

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


def imap_oauth_login(mail, username: str, tenant_id: str, client_id: str, client_secret: str) -> None:
    """Log an open IMAP connection in to a Microsoft 365 mailbox with XOAUTH2."""
    token = get_access_token(tenant_id, client_id, client_secret)
    try:
        mail.authenticate("XOAUTH2", lambda _challenge: xoauth2_string(username, token))
    except Exception as e:
        raise Microsoft365AuthError(
            f"Microsoft 365 IMAP login failed for {username}: {e}. Check that IMAP is enabled for the "
            "mailbox, that the app has the IMAP.AccessAsApp permission with admin consent, and that the "
            "app's service principal has access to this mailbox in Exchange Online."
        ) from None


PASSWORD_SIGNIN_BLOCKED_MESSAGE = (
    "Microsoft 365 refused the email address and password. Microsoft may have password "
    "sign-in (basic authentication) turned off for this mailbox, or IMAP may be disabled. "
    "Check the email address and password, and that IMAP is enabled for the mailbox. "
    "If password sign-in is blocked, use the optional Advanced: Azure app sign-in "
    "fields instead."
)


def uses_azure_app_signin(protocol: Optional[str], tenant_id: Optional[str], client_id: Optional[str],
                         client_secret: Optional[str]) -> bool:
    """OAuth is used only for Microsoft 365 when all three Azure fields are filled in."""
    return is_microsoft365(protocol) and bool(
        (tenant_id or "").strip() and (client_id or "").strip() and (client_secret or "")
    )


def looks_like_password_signin_refused(error: BaseException) -> bool:
    text = str(error).lower()
    return any(marker in text for marker in (
        "authenticate failed", "login failed", "authenticationfailed",
        "basic authentication is disabled", "logondenied", "invalid credentials",
    ))


def login_imap_for_account(mail, account_or_protocol, username: str, password: str,
                           tenant_id: Optional[str] = None, client_id: Optional[str] = None,
                           client_secret: Optional[str] = None) -> None:
    """Log in to IMAP the way this account's settings need.

    Microsoft 365 uses the mailbox password, unless tenant ID, client ID and
    client secret are all set, in which case it uses OAuth2 (XOAUTH2).
    """
    if uses_azure_app_signin(account_or_protocol, tenant_id, client_id, client_secret):
        imap_oauth_login(mail, username, tenant_id or "", client_id or "", client_secret or "")
        return
    try:
        mail.login(username, password)
    except Exception as e:
        if is_microsoft365(account_or_protocol) and looks_like_password_signin_refused(e):
            raise Microsoft365AuthError(f"{PASSWORD_SIGNIN_BLOCKED_MESSAGE} (Microsoft said: {e})") from None
        raise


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
