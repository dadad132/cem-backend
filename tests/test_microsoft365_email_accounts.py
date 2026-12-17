"""Microsoft 365 and Gmail as mail types for incoming email accounts.

The admin Email Accounts page offers IMAP, POP3, Microsoft 365 and Gmail.
Microsoft 365 signs in with delegated OAuth 2.0 (Sign in with Microsoft) and
IMAP XOAUTH2. App-only client credentials remain for shared mailboxes.
A password is not used.
"""
from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel, select

from app.core import microsoft365_mail as ms
from app.models.incoming_email_account import IncomingEmailAccount
from app.models.project import Project
from app.models.user import User
from app.models.workspace import Workspace


# ---------------------------------------------------------------- helpers

def test_normalize_protocol_names():
    assert ms.normalize_protocol(None) == "imap"
    assert ms.normalize_protocol("IMAP") == "imap"
    assert ms.normalize_protocol("POP3") == "pop3"
    assert ms.normalize_protocol("gmail") == "gmail"
    assert ms.normalize_protocol("microsoft365") == "microsoft365"
    assert ms.normalize_protocol("Office365") == "microsoft365"
    assert ms.is_microsoft365("microsoft365")
    assert not ms.is_microsoft365("gmail")


def test_provider_defaults():
    assert ms.apply_provider_defaults("microsoft365", "", None, False, "", "support@contoso.com") == (
        "microsoft365", "outlook.office365.com", 993, True, "support@contoso.com",
    )
    assert ms.apply_provider_defaults("gmail", "", 993, True, "a@gmail.com", "a@gmail.com")[:4] == (
        "gmail", "imap.gmail.com", 993, True,
    )
    # IMAP and POP3 keep what the admin typed
    assert ms.apply_provider_defaults("pop3", "mail.example.com", 995, True, "u", "u@example.com") == (
        "pop3", "mail.example.com", 995, True, "u",
    )
    assert ms.apply_provider_defaults("imap", "mail.example.com", 143, False, "u", "u") == (
        "imap", "mail.example.com", 143, False, "u",
    )


def test_xoauth2_string_format():
    assert ms.xoauth2_string("box@contoso.com", "tok") == b"user=box@contoso.com\x01auth=Bearer tok\x01\x01"


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_get_access_token_uses_client_credentials(monkeypatch):
    ms._token_cache.clear()
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["body"] = req.data.decode()
        return _Resp(json.dumps({"access_token": "abc", "expires_in": 3600}).encode())

    monkeypatch.setattr(ms.urllib.request, "urlopen", fake_urlopen)
    assert ms.get_access_token("tenant-1", "client-1", "s3cret") == "abc"
    assert seen["url"] == "https://login.microsoftonline.com/tenant-1/oauth2/v2.0/token"
    assert "grant_type=client_credentials" in seen["body"]
    assert "outlook.office365.com%2F.default" in seen["body"]
    # cached: a second call does not go to Microsoft again
    monkeypatch.setattr(ms.urllib.request, "urlopen", lambda *a, **k: pytest.fail("should be cached"))
    assert ms.get_access_token("tenant-1", "client-1", "s3cret") == "abc"


def test_get_access_token_reports_microsoft_error(monkeypatch):
    ms._token_cache.clear()

    def fake_urlopen(req, timeout=None):
        body = json.dumps({"error": "invalid_client", "error_description": "AADSTS7000215: Invalid client secret.\r\nTrace"}).encode()
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(body))

    monkeypatch.setattr(ms.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ms.Microsoft365AuthError) as err:
        ms.get_access_token("t", "c", "wrong")
    assert "AADSTS7000215" in str(err.value)
    assert "wrong" not in str(err.value)


def test_get_access_token_requires_all_fields():
    with pytest.raises(ms.Microsoft365AuthError) as err:
        ms.get_access_token("", "client", "")
    assert "tenant" in str(err.value) and "secret" in str(err.value)


class FakeIMAP:
    def __init__(self):
        self.calls = []

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def authenticate(self, mechanism, authobject):
        self.calls.append(("authenticate", mechanism, authobject(b"")))


def test_login_imap_for_account_uses_xoauth2_for_microsoft365(monkeypatch):
    monkeypatch.setattr(ms, "get_access_token", lambda t, c, s: "tok")
    monkeypatch.setattr(ms, "refresh_delegated_access_token", lambda *a, **k: "tok2")
    m = FakeIMAP()
    ms.login_imap_for_account(m, "imap", "u", "p")
    ms.login_imap_for_account(m, "gmail", "g", "app-pass")
    # A Microsoft 365 password is not sent. No refresh token and no app-only
    # details means the admin must reconnect.
    with pytest.raises(ms.Microsoft365ReconnectRequired) as reconnect:
        ms.login_imap_for_account(m, "microsoft365", "box@contoso.com", "pw")
    assert "Reconnect with Microsoft" in str(reconnect.value)
    # Partly filled Azure fields are not app-only, and still not a password login.
    with pytest.raises(ms.Microsoft365ReconnectRequired):
        ms.login_imap_for_account(m, "microsoft365", "box@contoso.com", "pw", "t", "c", None)
    # All three Azure fields: app-only XOAUTH2.
    ms.login_imap_for_account(m, "microsoft365", "box@contoso.com", "", "t", "c", "s")
    # A refresh token: delegated XOAUTH2, password ignored.
    ms.login_imap_for_account(
        m, "microsoft365", "box@contoso.com", "pw",
        refresh_token="refresh-1", oauth_client_id="c", oauth_client_secret="s", oauth_tenant_id="t",
    )
    assert m.calls == [
        ("login", "u", "p"),
        ("login", "g", "app-pass"),
        ("authenticate", "XOAUTH2", b"user=box@contoso.com\x01auth=Bearer tok\x01\x01"),
        ("authenticate", "XOAUTH2", b"user=box@contoso.com\x01auth=Bearer tok2\x01\x01"),
    ]


class RefusingIMAP:
    def login(self, user, password):
        import imaplib
        raise imaplib.IMAP4.error(b"LOGIN failed.")


def test_microsoft365_without_oauth_asks_to_reconnect_and_does_not_send_the_password():
    box = RefusingIMAP()
    with pytest.raises(ms.Microsoft365ReconnectRequired) as err:
        ms.login_imap_for_account(box, "microsoft365", "box@contoso.com", "pw")
    assert "Reconnect with Microsoft" in str(err.value)
    assert not hasattr(box, "calls")


def test_other_providers_keep_their_original_login_error():
    import imaplib
    with pytest.raises(imaplib.IMAP4.error):
        ms.login_imap_for_account(RefusingIMAP(), "imap", "u", "p")


def test_email_accounts_template_offers_four_mail_types():
    from pathlib import Path

    html = Path("app/templates/admin/email_accounts.html").read_text()
    for value in ('value="imap"', 'value="pop3"', 'value="microsoft365"', 'value="gmail"'):
        assert html.count(value) >= 2, value  # add form and edit form
    for field in ("ms365_tenant_id", "ms365_client_id", "ms365_client_secret"):
        assert html.count(f'name="{field}"') >= 2, field
    assert "Sign in with Microsoft" in html
    assert "Reconnect with Microsoft" in html


# ---------------------------------------------------------------- routes

class FakeForm(dict):
    pass


def _request(user_id, form=None):
    async def _form():
        return FakeForm(form or {})

    return SimpleNamespace(
        session={"user_id": user_id},
        state=SimpleNamespace(),
        headers={},
        form=_form,
        url=SimpleNamespace(path="/web/admin/email-accounts", scheme="https", netloc="crm.test"),
        query_params={},
    )


async def _seed(tmp_path):
    import app.models  # noqa: F401

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ms365.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    db = AsyncSession(engine, expire_on_commit=False)
    ws = Workspace(name="Acme", timezone="UTC")
    db.add(ws)
    await db.flush()
    admin = User(username="admin", full_name="Admin", hashed_password="x", email="admin@acme.test",
                 workspace_id=ws.id, is_admin=True, is_active=True)
    db.add(admin)
    await db.flush()
    project = Project(name="Support", workspace_id=ws.id, owner_id=admin.id, is_archived=False)
    db.add(project)
    await db.commit()
    return db, admin, project


@pytest.mark.asyncio
async def test_add_microsoft365_account_saves_oauth_settings(tmp_path):
    from app.web.routes import web_admin_email_accounts_add

    db, admin, project = await _seed(tmp_path)
    req = _request(admin.id, {
        "name": "M365 Support",
        "email_address": "support@contoso.com",
        "project_id": str(project.id),
        "protocol": "microsoft365",
        "ms365_tenant_id": "tenant-1",
        "ms365_client_id": "client-1",
        "ms365_client_secret": "secret-1",
        "skip_test": "on",
        "default_priority": "medium",
        "default_category": "support",
    })
    await web_admin_email_accounts_add(req, db)
    assert req.session.get("flash_type") == "success", req.session.get("flash_message")
    acct = (await db.execute(select(IncomingEmailAccount))).scalars().one()
    assert acct.protocol == "microsoft365"
    assert acct.imap_host == "outlook.office365.com"
    assert acct.imap_port == 993 and acct.imap_use_ssl is True
    assert acct.imap_username == "support@contoso.com"
    assert (acct.ms365_tenant_id, acct.ms365_client_id, acct.ms365_client_secret) == ("tenant-1", "client-1", "secret-1")
    await db.close()


@pytest.mark.asyncio
async def test_add_microsoft365_without_app_or_server_oauth_is_rejected(tmp_path, monkeypatch):
    from app.web.routes import web_admin_email_accounts_add

    def _no_app(**_k):
        raise ms.Microsoft365AuthError(ms.APP_NOT_CONFIGURED_MESSAGE)

    monkeypatch.setattr(ms, "resolve_delegated_app", _no_app)
    db, admin, project = await _seed(tmp_path)
    req = _request(admin.id, {
        "name": "M365",
        "email_address": "support@contoso.com",
        "project_id": str(project.id),
        "protocol": "microsoft365",
        "ms365_tenant_id": "tenant-1",
        "skip_test": "on",
    })
    await web_admin_email_accounts_add(req, db)
    assert req.session.get("flash_type") == "error"
    assert "not set up" in req.session.get("flash_message")
    assert (await db.execute(select(IncomingEmailAccount))).scalars().all() == []
    await db.close()


async def _unused():
    pass


@pytest.mark.asyncio
async def test_add_gmail_account_gets_gmail_server(tmp_path):
    from app.web.routes import web_admin_email_accounts_add

    db, admin, project = await _seed(tmp_path)
    req = _request(admin.id, {
        "name": "Gmail",
        "email_address": "help@gmail.com",
        "project_id": str(project.id),
        "protocol": "gmail",
        "imap_username": "help@gmail.com",
        "imap_password": "app-password",
        "imap_use_ssl": "on",
        "skip_test": "on",
    })
    await web_admin_email_accounts_add(req, db)
    assert req.session.get("flash_type") == "success", req.session.get("flash_message")
    acct = (await db.execute(select(IncomingEmailAccount))).scalars().one()
    assert acct.protocol == "gmail"
    assert acct.imap_host == "imap.gmail.com" and acct.imap_port == 993
    assert acct.ms365_client_secret is None
    await db.close()


@pytest.mark.asyncio
async def test_update_switches_imap_account_to_microsoft365(tmp_path, monkeypatch):
    import imaplib
    from app.web.routes import web_admin_email_accounts_update

    db, admin, project = await _seed(tmp_path)
    acct = IncomingEmailAccount(
        workspace_id=admin.workspace_id, name="Old", email_address="support@contoso.com",
        project_id=project.id, protocol="imap", imap_host="mail.contoso.com", imap_port=993,
        imap_username="support@contoso.com", imap_password="pw", imap_use_ssl=True,
    )
    db.add(acct)
    await db.commit()
    await db.refresh(acct)

    logins = []

    class FakeConn:
        def __init__(self, host, port, *a, **k):
            logins.append(("connect", host, port))

        def authenticate(self, mechanism, authobject):
            logins.append(("authenticate", mechanism))

        def login(self, u, p):
            logins.append(("login", u))

        def select(self, folder):
            return "OK", [b"1"]

        def close(self):
            pass

        def logout(self):
            pass

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeConn)
    monkeypatch.setattr(ms, "get_access_token", lambda t, c, s: "tok")

    req = _request(admin.id, {
        "name": "Old",
        "email_address": "support@contoso.com",
        "project_id": str(project.id),
        "protocol": "microsoft365",
        "imap_host": "mail.contoso.com",
        "imap_port": "993",
        "imap_username": "support@contoso.com",
        "imap_use_ssl": "on",
        "is_active": "on",
        "ms365_tenant_id": "tenant-2",
        "ms365_client_id": "client-2",
        "ms365_client_secret": "secret-2",
    })
    await web_admin_email_accounts_update(acct.id, req, db)
    assert req.session.get("flash_type") == "success", req.session.get("flash_message")
    await db.refresh(acct)
    assert acct.protocol == "microsoft365"
    assert acct.imap_host == "outlook.office365.com"
    assert acct.ms365_tenant_id == "tenant-2" and acct.ms365_client_secret == "secret-2"
    assert ("connect", "outlook.office365.com", 993) in logins
    assert ("authenticate", "XOAUTH2") in logins
    assert not any(c[0] == "login" for c in logins)
    await db.close()


@pytest.mark.asyncio
async def test_startup_adds_microsoft365_columns_to_existing_table(tmp_path, monkeypatch):
    import sqlite3
    from app.core import database

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE incoming_email_account (id INTEGER PRIMARY KEY, workspace_id INTEGER NOT NULL, "
        "name VARCHAR NOT NULL, email_address VARCHAR NOT NULL, protocol VARCHAR NOT NULL, "
        "imap_host VARCHAR NOT NULL, imap_port INTEGER NOT NULL, imap_username VARCHAR NOT NULL, "
        "imap_password VARCHAR NOT NULL, imap_use_ssl BOOLEAN NOT NULL, is_active BOOLEAN NOT NULL, "
        "default_priority VARCHAR NOT NULL, default_category VARCHAR NOT NULL, created_at DATETIME, updated_at DATETIME)"
    )
    conn.commit()
    conn.close()

    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    monkeypatch.setattr(database, "engine", engine)
    await database.init_models()
    await engine.dispose()

    conn = sqlite3.connect(path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(incoming_email_account)")}
    conn.close()
    assert {
        "ms365_tenant_id", "ms365_client_id", "ms365_client_secret",
        "ms365_refresh_token", "ms365_needs_reconnect",
        "ms365_oauth_tenant_id", "ms365_oauth_client_id", "ms365_oauth_client_secret",
    } <= cols


def _jwt(payload: dict) -> str:
    import base64
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"hdr.{body}.sig"


def test_refresh_token_is_encrypted_at_rest():
    cipher = ms.encrypt_refresh_token("refresh-plain")
    assert cipher and "refresh-plain" not in cipher
    assert cipher.startswith("gAAAA")
    assert ms.decrypt_refresh_token(cipher) == "refresh-plain"


def test_exchange_authorization_code_sends_pkce_and_delegated_scope(monkeypatch):
    ms._token_cache.clear()
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["body"] = req.data.decode()
        payload = {
            "access_token": "access-1",
            "refresh_token": "refresh-1",
            "expires_in": 3600,
            "id_token": _jwt({"tid": "tenant-9", "preferred_username": "support@contoso.com", "email": "support@contoso.com"}),
        }
        return _Resp(json.dumps(payload).encode())

    monkeypatch.setattr(ms.urllib.request, "urlopen", fake_urlopen)
    tokens = ms.exchange_authorization_code(
        tenant="organizations", client_id="cid", client_secret="sec", code="auth-code",
        redirect_uri="https://crm.test/web/admin/email-accounts/microsoft/callback",
        code_verifier="verifier-1",
    )
    assert tokens["access_token"] == "access-1"
    assert tokens["refresh_token"] == "refresh-1"
    assert tokens["tenant_id"] == "tenant-9"
    assert tokens["email"] == "support@contoso.com"
    assert seen["url"] == "https://login.microsoftonline.com/organizations/oauth2/v2.0/token"
    body = seen["body"]
    assert "grant_type=authorization_code" in body
    assert "code=auth-code" in body
    assert "code_verifier=verifier-1" in body
    assert "offline_access" in body
    assert "IMAP.AccessAsUser.All" in urllib.parse.unquote(body)
    assert ms.mailbox_matches("Support@contoso.com", tokens)


def test_refresh_delegated_access_token_rotates_and_caches(monkeypatch):
    ms._delegated_cache.clear()
    seen = {"n": 0}

    def fake_urlopen(req, timeout=None):
        seen["n"] += 1
        seen["body"] = req.data.decode()
        seen["url"] = req.full_url
        return _Resp(json.dumps({
            "access_token": "access-1", "refresh_token": "refresh-2", "expires_in": 3600,
        }).encode())

    monkeypatch.setattr(ms.urllib.request, "urlopen", fake_urlopen)
    state = {}
    token = ms.refresh_delegated_access_token(
        "refresh-1", "cid", "sec", "tenant-9", token_state=state,
    )
    assert token == "access-1"
    assert state["refresh_token"] == "refresh-2"
    assert seen["url"].endswith("/tenant-9/oauth2/v2.0/token")
    assert "grant_type=refresh_token" in seen["body"]
    assert "refresh_token=refresh-1" in seen["body"]
    # The rotated token is what gets cached, so a repeat with the new token
    # does not call Microsoft again.
    again = ms.refresh_delegated_access_token("refresh-2", "cid", "sec", "tenant-9")
    assert again == "access-1"
    assert seen["n"] == 1


def test_expired_refresh_token_raises_reconnect_and_skips_xoauth2(monkeypatch):
    ms._delegated_cache.clear()

    def fake_urlopen(req, timeout=None):
        body = json.dumps({
            "error": "invalid_grant",
            "error_description": "AADSTS700082: The refresh token has expired due to inactivity.",
        }).encode()
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(body))

    monkeypatch.setattr(ms.urllib.request, "urlopen", fake_urlopen)
    box = FakeIMAP()
    with pytest.raises(ms.Microsoft365ReconnectRequired) as err:
        ms.login_imap_for_account(
            box, "microsoft365", "box@contoso.com", "old-password",
            refresh_token="dead", oauth_client_id="cid", oauth_client_secret="sec",
            oauth_tenant_id="tenant-9",
        )
    assert "Reconnect with Microsoft" in str(err.value)
    assert "AADSTS700082" in str(err.value)
    assert box.calls == []
    assert "old-password" not in str(err.value)
    assert "sec" not in str(err.value)


def test_server_oauth_secret_is_encrypted(tmp_path, monkeypatch):
    from app.core import server_settings

    monkeypatch.setattr(server_settings, "SETTINGS_FILE", tmp_path / "server_settings.json")
    ms.save_server_oauth_app("app-client", "super-secret-value")
    raw = (tmp_path / "server_settings.json").read_text()
    assert "super-secret-value" not in raw
    status = ms.server_app_status()
    assert status["configured"] and status["source"] == "console"
    assert status["client_id"] == "app-client"
    assert ms.resolve_delegated_app() == ("app-client", "super-secret-value", "organizations")
    # A per-account override wins over the server app.
    assert ms.resolve_delegated_app(client_id="own", client_secret="own-secret", tenant="contoso") == (
        "own", "own-secret", "contoso",
    )


@pytest.mark.asyncio
async def test_add_microsoft365_with_only_a_password_does_not_connect(tmp_path, monkeypatch):
    import imaplib
    from app.web.routes import web_admin_email_accounts_add

    def _no_app(**_k):
        raise ms.Microsoft365AuthError(ms.APP_NOT_CONFIGURED_MESSAGE)

    monkeypatch.setattr(ms, "resolve_delegated_app", _no_app)

    def _refuse(*_a, **_k):
        raise AssertionError("password sign-in must not open IMAP")

    monkeypatch.setattr(imaplib, "IMAP4_SSL", _refuse)
    db, admin, project = await _seed(tmp_path)
    req = _request(admin.id, {
        "name": "M365",
        "email_address": "support@contoso.com",
        "project_id": str(project.id),
        "protocol": "microsoft365",
        "imap_password": "mailbox-pass",
    })
    await web_admin_email_accounts_add(req, db)
    assert req.session.get("flash_type") == "error"
    assert "not set up" in req.session.get("flash_message")
    assert (await db.execute(select(IncomingEmailAccount))).scalars().all() == []
    await db.close()


@pytest.mark.asyncio
async def test_sign_in_with_microsoft_stores_encrypted_refresh_token(tmp_path, monkeypatch):
    import imaplib
    from app.web.routes import web_admin_email_accounts_add, web_admin_email_accounts_microsoft_callback

    monkeypatch.setattr(ms, "resolve_delegated_app", lambda **k: ("cid", "client-secret-value", k.get("tenant") or "organizations"))
    monkeypatch.setattr(ms, "oauth_redirect_uri", lambda: "https://crm.test/web/admin/email-accounts/microsoft/callback")

    db, admin, project = await _seed(tmp_path)
    req = _request(admin.id, {
        "name": "M365 Support",
        "email_address": "support@contoso.com",
        "project_id": str(project.id),
        "protocol": "microsoft365",
        "default_priority": "high",
        "default_category": "support",
    })
    response = await web_admin_email_accounts_add(req, db)
    location = response.headers["location"]
    assert response.status_code == 302
    assert location.startswith("https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize?")
    assert "code_challenge=" in location and "code_challenge_method=S256" in location
    assert "offline_access" in urllib.parse.unquote(location)
    assert "IMAP.AccessAsUser.All" in location
    assert (await db.execute(select(IncomingEmailAccount))).scalars().all() == []
    from app.models.incoming_email_account import Ms365OAuthPending
    pending_row = (await db.execute(select(Ms365OAuthPending))).scalars().one()
    assert pending_row.payload.startswith("gAAAA")
    assert "client-secret-value" not in pending_row.payload

    def fake_urlopen(req_obj, timeout=None):
        body = req_obj.data.decode()
        assert "grant_type=authorization_code" in body
        assert "code_verifier=" in body
        payload = {
            "access_token": "access-1",
            "refresh_token": "refresh-1",
            "expires_in": 3600,
            "id_token": _jwt({"tid": "tenant-9", "preferred_username": "support@contoso.com"}),
        }
        return _Resp(json.dumps(payload).encode())

    monkeypatch.setattr(ms.urllib.request, "urlopen", fake_urlopen)

    class FakeConn:
        def __init__(self, host, port, *a, **k):
            assert (host, port) == ("outlook.office365.com", 993)

        def authenticate(self, mechanism, authobject):
            assert mechanism == "XOAUTH2"
            assert authobject(b"") == ms.xoauth2_string("support@contoso.com", "access-1")

        def select(self, folder):
            return "OK", [b"1"]

        def logout(self):
            pass

    monkeypatch.setattr(imaplib, "IMAP4_SSL", FakeConn)
    callback = _request(admin.id)
    callback.session = req.session
    callback.query_params = {"code": "auth-code", "state": req.session["ms365_oauth_state"]}
    await web_admin_email_accounts_microsoft_callback(callback, db)
    assert callback.session.get("flash_type") == "success", callback.session.get("flash_message")
    acct = (await db.execute(select(IncomingEmailAccount))).scalars().one()
    assert acct.protocol == "microsoft365"
    assert acct.imap_username == "support@contoso.com"
    assert acct.default_priority == "high"
    assert "refresh-1" not in (acct.ms365_refresh_token or "")
    assert ms.decrypt_refresh_token(acct.ms365_refresh_token) == "refresh-1"
    assert acct.ms365_oauth_tenant_id == "tenant-9"
    assert acct.ms365_needs_reconnect is False
    assert acct.ms365_client_id is None and acct.ms365_client_secret is None
    assert ms.auth_mode(acct) == "delegated"
    await db.close()


@pytest.mark.asyncio
async def test_sign_in_as_a_different_mailbox_is_not_saved(tmp_path, monkeypatch):
    import imaplib
    from app.web.routes import web_admin_email_accounts_add, web_admin_email_accounts_microsoft_callback

    monkeypatch.setattr(ms, "resolve_delegated_app", lambda **k: ("cid", "sec", "organizations"))
    monkeypatch.setattr(ms, "oauth_redirect_uri", lambda: "https://crm.test/cb")
    db, admin, project = await _seed(tmp_path)
    req = _request(admin.id, {
        "name": "M365",
        "email_address": "support@contoso.com",
        "project_id": str(project.id),
        "protocol": "microsoft365",
    })
    await web_admin_email_accounts_add(req, db)

    def fake_urlopen(req_obj, timeout=None):
        payload = {
            "access_token": "access-1",
            "refresh_token": "refresh-1",
            "expires_in": 3600,
            "id_token": _jwt({"tid": "tenant-9", "preferred_username": "other@contoso.com"}),
        }
        return _Resp(json.dumps(payload).encode())

    monkeypatch.setattr(ms.urllib.request, "urlopen", fake_urlopen)

    class RefusingConn:
        def __init__(self, *a, **k):
            pass

        def authenticate(self, *a, **k):
            import imaplib as _imap
            raise _imap.IMAP4.error("AUTHENTICATE failed.")

        def logout(self):
            pass

    monkeypatch.setattr(imaplib, "IMAP4_SSL", RefusingConn)
    callback = _request(admin.id)
    callback.session = req.session
    callback.query_params = {"code": "auth-code", "state": req.session["ms365_oauth_state"]}
    await web_admin_email_accounts_microsoft_callback(callback, db)
    assert callback.session.get("flash_type") == "error"
    assert "other@contoso.com" in callback.session.get("flash_message")
    assert (await db.execute(select(IncomingEmailAccount))).scalars().all() == []
    await db.close()


class _PollingIMAP:
    """Enough of IMAP for one empty poll."""

    def __init__(self, calls):
        self.calls = calls

    def __call__(self, host, port, *a, **k):
        self.calls.append(("connect", host, port))
        self.calls_ref = self.calls
        return self

    def login(self, u, p):
        self.calls.append(("login", u, p))

    def authenticate(self, mechanism, authobject):
        self.calls.append(("authenticate", mechanism, authobject(b"")))

    def select(self, folder, *a):
        return "OK", [b"0"]

    def status(self, *a):
        return "OK", [b'"INBOX" (UIDVALIDITY 1)']

    def uid(self, *a):
        return "OK", [b""]

    def close(self):
        pass

    def logout(self):
        pass


@pytest.mark.asyncio
async def test_background_fetch_skips_password_only_microsoft365(tmp_path, monkeypatch):
    import imaplib
    from app.core import email_to_ticket_v2

    db, admin, project = await _seed(tmp_path)
    acct = IncomingEmailAccount(
        workspace_id=admin.workspace_id, name="M365", email_address="support@contoso.com",
        project_id=project.id, protocol="microsoft365", imap_host="outlook.office365.com", imap_port=993,
        imap_username="support@contoso.com", imap_password="mailbox-pass", imap_use_ssl=True,
    )
    db.add(acct)
    await db.commit()
    await db.refresh(acct)
    calls = []
    monkeypatch.setattr(imaplib, "IMAP4_SSL", _PollingIMAP(calls))
    tickets = await email_to_ticket_v2.process_email_account(db, acct)
    assert tickets == []
    assert calls == []
    assert ms.auth_mode(acct) == "reconnect"
    await db.close()


@pytest.mark.asyncio
async def test_background_fetch_marks_reconnect_when_refresh_is_revoked(tmp_path, monkeypatch):
    import imaplib
    from app.core import email_to_ticket_v2

    db, admin, project = await _seed(tmp_path)
    acct = IncomingEmailAccount(
        workspace_id=admin.workspace_id, name="M365", email_address="support@contoso.com",
        project_id=project.id, protocol="microsoft365", imap_host="outlook.office365.com", imap_port=993,
        imap_username="support@contoso.com", imap_password="", imap_use_ssl=True,
        ms365_refresh_token=ms.encrypt_refresh_token("refresh-1"),
        ms365_oauth_client_id="cid", ms365_oauth_client_secret="sec", ms365_oauth_tenant_id="tenant-9",
    )
    db.add(acct)
    await db.commit()
    await db.refresh(acct)
    calls = []

    def _revoked(*_a, **_k):
        raise ms.Microsoft365ReconnectRequired(ms.RECONNECT_MESSAGE)

    monkeypatch.setattr(ms, "refresh_delegated_access_token", _revoked)
    monkeypatch.setattr(imaplib, "IMAP4_SSL", _PollingIMAP(calls))
    tickets = await email_to_ticket_v2.process_email_account(db, acct)
    assert tickets == []
    assert acct.ms365_needs_reconnect is True
    assert ms.auth_mode(acct) == "reconnect"
    # The next poll does not open IMAP again.
    before = len(calls)
    again = await email_to_ticket_v2.process_email_account(db, acct)
    assert again == []
    assert len(calls) == before
    await db.close()


@pytest.mark.asyncio
async def test_background_fetch_uses_xoauth2_for_app_only_and_rotated_refresh(tmp_path, monkeypatch):
    import imaplib
    from app.core import email_to_ticket_v2

    db, admin, project = await _seed(tmp_path)
    app_only = IncomingEmailAccount(
        workspace_id=admin.workspace_id, name="Shared", email_address="shared@contoso.com",
        project_id=project.id, protocol="microsoft365", imap_host="outlook.office365.com", imap_port=993,
        imap_username="shared@contoso.com", imap_password="", imap_use_ssl=True,
        ms365_tenant_id="tenant-1", ms365_client_id="client-1", ms365_client_secret="secret-1",
    )
    delegated = IncomingEmailAccount(
        workspace_id=admin.workspace_id, name="User", email_address="user@contoso.com",
        project_id=project.id, protocol="microsoft365", imap_host="outlook.office365.com", imap_port=993,
        imap_username="user@contoso.com", imap_password="", imap_use_ssl=True,
        ms365_refresh_token=ms.encrypt_refresh_token("refresh-1"),
        ms365_oauth_client_id="cid", ms365_oauth_client_secret="sec", ms365_oauth_tenant_id="tenant-9",
    )
    db.add(app_only)
    db.add(delegated)
    await db.commit()
    await db.refresh(app_only)
    await db.refresh(delegated)

    calls = []
    monkeypatch.setattr(ms, "get_access_token", lambda t, c, s: "app-token")

    def _refresh(refresh_token, client_id, client_secret, tenant_id, token_state=None, timeout=15.0):
        assert refresh_token == "refresh-1"
        if token_state is not None:
            token_state["refresh_token"] = "refresh-2"
        return "user-token"

    monkeypatch.setattr(ms, "refresh_delegated_access_token", _refresh)
    monkeypatch.setattr(imaplib, "IMAP4_SSL", _PollingIMAP(calls))
    await email_to_ticket_v2.process_email_account(db, app_only)
    await email_to_ticket_v2.process_email_account(db, delegated)
    assert ("authenticate", "XOAUTH2", ms.xoauth2_string("shared@contoso.com", "app-token")) in calls
    assert ("authenticate", "XOAUTH2", ms.xoauth2_string("user@contoso.com", "user-token")) in calls
    assert not any(c[0] == "login" for c in calls)
    await db.refresh(delegated)
    assert ms.decrypt_refresh_token(delegated.ms365_refresh_token) == "refresh-2"
    await db.close()
