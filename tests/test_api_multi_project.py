"""Multi-project selection for external API endpoints and scoped API keys."""
from __future__ import annotations

import hashlib
import re
import socket
import sqlite3
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from fastapi.templating import Jinja2Templates
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel, select
from starlette.middleware.sessions import SessionMiddleware

from app.api.routes import external
from app.core import api_webhooks, database as dbmod
from app.core.api_scopes import (
    has_project_filter,
    parse_project_ids,
    project_matches_key_scope,
    ticket_matches_key_scope,
    ticket_scope_sql_filter,
)
from app.models.api_key import APIKey
from app.models.enums import TaskStatus
from app.models.project import Project
from app.models.task import Task
from app.models.task_extensions import TaskTimeEntry, TimeLog
from app.models.ticket import Ticket, TicketComment, TicketTimeEntry
from app.models.user import User
from app.models.workspace import Workspace
from app.web import routes as web

KEY_FULL = "cem_mp_full0123456789abcd"
KEY_MULTI_PROJ = "cem_mp_two0123456789abcdef"
KEY_ONE_PROJ = "cem_mp_one0123456789abcdef"
KEY_CO_AND_PROJ = "cem_mp_coproj0123456789ab"
NOW = datetime.utcnow().replace(microsecond=0)


@pytest.fixture(autouse=True)
def _legacy_template_call(monkeypatch):
    def render(name, context, *args, **kwargs):
        return Jinja2Templates.TemplateResponse(
            web.templates, context.get("request"), name, context, *args, **kwargs
        )

    monkeypatch.setattr(web, "_original_template_response", render)


def _key(raw: str, workspace_id: int, name: str, **fields) -> APIKey:
    return APIKey(
        workspace_id=workspace_id,
        name=name,
        key_prefix=raw[:12],
        key_hash=hashlib.sha256(raw.encode()).hexdigest(),
        **fields,
    )


def _headers(key: str) -> dict[str, str]:
    return {"X-API-Key": key}


def test_parse_project_ids_and_matching():
    assert parse_project_ids(None) is None
    assert parse_project_ids("") is None
    assert parse_project_ids(" , , ") is None
    assert parse_project_ids(" 3, 1 , 3, abc, -2, 0, 2 ") == (3, 1, 2)

    unrestricted = APIKey(workspace_id=1, name="u", key_prefix="cem_u", key_hash="u")
    assert has_project_filter(unrestricted) is False
    assert project_matches_key_scope(unrestricted, None) is True
    assert project_matches_key_scope(unrestricted, 99) is True

    scoped = APIKey(
        workspace_id=1, name="s", key_prefix="cem_s", key_hash="s",
        allowed_project_ids="10, 20",
    )
    assert has_project_filter(scoped) is True
    assert project_matches_key_scope(scoped, 10) is True
    assert project_matches_key_scope(scoped, 20) is True
    assert project_matches_key_scope(scoped, 30) is False
    assert project_matches_key_scope(scoped, None) is False

    combined = APIKey(
        workspace_id=1, name="c", key_prefix="cem_c", key_hash="c",
        allowed_company="Mobilis", allowed_project_ids="10,20",
    )
    assert ticket_matches_key_scope(combined, guest_company="Mobilis", guest_email=None, project_id=10)
    assert not ticket_matches_key_scope(combined, guest_company="Mobilis", guest_email=None, project_id=30)
    assert not ticket_matches_key_scope(combined, guest_company="Acme", guest_email=None, project_id=10)
    assert ticket_scope_sql_filter(combined) is not None


@pytest.mark.asyncio
async def test_startup_migration_adds_allowed_project_ids(tmp_path, monkeypatch):
    import app.models  # noqa: F401

    path = tmp_path / "legacy-project-scope.db"
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            'CREATE TABLE "apikey" (id INTEGER PRIMARY KEY, workspace_id INTEGER NOT NULL, '
            'name VARCHAR NOT NULL, key_prefix VARCHAR NOT NULL, key_hash VARCHAR NOT NULL, '
            'is_active BOOLEAN NOT NULL DEFAULT 1, created_at TIMESTAMP)'
        )
        conn.execute(
            "INSERT INTO apikey (workspace_id, name, key_prefix, key_hash) "
            "VALUES (1, 'Legacy', 'cem_old', 'legacy-hash')"
        )
        conn.commit()
    finally:
        conn.close()

    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    monkeypatch.setattr(dbmod, "engine", engine)
    try:
        await dbmod.init_models()
        await dbmod.init_models()
    finally:
        await engine.dispose()

    conn = sqlite3.connect(str(path))
    try:
        cols = [row[1] for row in conn.execute('PRAGMA table_info("apikey")')]
        assert cols.count("allowed_project_ids") == 1
        row = conn.execute(
            "SELECT allowed_project_ids FROM apikey WHERE key_hash = 'legacy-hash'"
        ).fetchone()
        assert row == (None,)
    finally:
        conn.close()


@pytest_asyncio.fixture
async def env(tmp_path):
    import app.models  # noqa: F401

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'multi_proj.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    db = AsyncSession(engine, expire_on_commit=False, autoflush=False)

    ws = Workspace(name="HubConnect", timezone="UTC")
    other_ws = Workspace(name="Foreign", timezone="UTC")
    db.add_all([ws, other_ws])
    await db.flush()

    admin = User(username="jp", hashed_password="x", is_admin=True, workspace_id=ws.id)
    outsider = User(username="other", hashed_password="x", is_admin=True, workspace_id=other_ws.id)
    db.add_all([admin, outsider])
    await db.flush()

    p1 = Project(name="Alpha", workspace_id=ws.id, owner_id=admin.id)
    p2 = Project(name="Beta", workspace_id=ws.id, owner_id=admin.id)
    p3 = Project(name="Gamma", workspace_id=ws.id, owner_id=admin.id)
    p_other = Project(name="Foreign Project", workspace_id=other_ws.id, owner_id=outsider.id)
    db.add_all([p1, p2, p3, p_other])
    await db.flush()

    t1 = Ticket(
        ticket_number="TKT-2026-40001", subject="Alpha ticket", workspace_id=ws.id,
        related_project_id=p1.id, guest_company="Mobilis", guest_email="a@mobilis.co.za",
        created_at=NOW - timedelta(hours=3), updated_at=NOW - timedelta(hours=3),
    )
    t2 = Ticket(
        ticket_number="TKT-2026-40002", subject="Beta ticket", workspace_id=ws.id,
        related_project_id=p2.id, guest_company="Acme", guest_email="b@acme.test",
        created_at=NOW - timedelta(hours=2), updated_at=NOW - timedelta(hours=2),
    )
    t3 = Ticket(
        ticket_number="TKT-2026-40003", subject="Gamma ticket", workspace_id=ws.id,
        related_project_id=p3.id, guest_company="Mobilis", guest_email="c@mobilis.co.za",
        created_at=NOW - timedelta(hours=1), updated_at=NOW - timedelta(hours=1),
    )
    t_none = Ticket(
        ticket_number="TKT-2026-40004", subject="No project", workspace_id=ws.id,
        related_project_id=None, guest_company="Mobilis",
        created_at=NOW, updated_at=NOW,
    )
    db.add_all([t1, t2, t3, t_none])
    await db.flush()

    db.add_all([
        TicketComment(ticket_id=t1.id, user_id=admin.id, content="Alpha note", created_at=NOW),
        TicketComment(ticket_id=t2.id, user_id=admin.id, content="Beta note", created_at=NOW),
        TicketComment(ticket_id=t3.id, user_id=admin.id, content="Gamma note", created_at=NOW),
    ])

    k1 = Task(title="Alpha done", project_id=p1.id, creator_id=admin.id, status=TaskStatus.done)
    k2 = Task(title="Beta done", project_id=p2.id, creator_id=admin.id, status=TaskStatus.done)
    k3 = Task(title="Gamma done", project_id=p3.id, creator_id=admin.id, status=TaskStatus.done)
    db.add_all([k1, k2, k3])
    await db.flush()

    db.add_all([
        TicketTimeEntry(ticket_id=t1.id, user_id=admin.id, started_at=NOW - timedelta(hours=2), ended_at=NOW - timedelta(hours=1)),
        TicketTimeEntry(ticket_id=t3.id, user_id=admin.id, started_at=NOW - timedelta(hours=2), ended_at=NOW - timedelta(hours=1)),
        TaskTimeEntry(task_id=k2.id, user_id=admin.id, started_at=NOW - timedelta(hours=2), ended_at=NOW - timedelta(hours=1)),
        TaskTimeEntry(task_id=k3.id, user_id=admin.id, started_at=NOW - timedelta(hours=2), ended_at=NOW - timedelta(hours=1)),
        TimeLog(task_id=k1.id, user_id=admin.id, hours=1.0, logged_at=NOW - timedelta(minutes=30)),
    ])

    db.add_all([
        _key(KEY_FULL, ws.id, "Full"),
        _key(
            KEY_MULTI_PROJ, ws.id, "Alpha+Beta",
            scopes="tickets:read,tickets:create,tickets:update,tickets:comment,tasks:read,tasks:write,projects:read,time:read,overview:read",
            allowed_project_ids=f"{p1.id},{p2.id}",
        ),
        _key(
            KEY_ONE_PROJ, ws.id, "Alpha only",
            scopes="tickets:read,tickets:create,projects:read,tasks:read",
            allowed_project_ids=str(p1.id),
        ),
        _key(
            KEY_CO_AND_PROJ, ws.id, "Mobilis Alpha+Beta",
            scopes="tickets:read",
            allowed_company="Mobilis",
            allowed_project_ids=f"{p1.id},{p2.id}",
        ),
    ])
    await db.commit()

    app = FastAPI()

    @app.get("/_login")
    async def _login(request: Request):
        request.session["user_id"] = admin.id
        return {"ok": True}

    app.include_router(external.router, prefix="/api")
    app.include_router(web.router, prefix="/web")
    app.add_middleware(SessionMiddleware, secret_key="cem-multi-project-test")

    async def session():
        async with AsyncSession(engine, expire_on_commit=False) as s:
            yield s

    app.dependency_overrides[dbmod.get_session] = session
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    await client.get("/_login")

    yield dict(
        client=client, db=db, ws=ws, other_ws=other_ws, admin=admin,
        projects=(p1, p2, p3, p_other), tickets=(t1, t2, t3, t_none), tasks=(k1, k2, k3),
    )

    await client.aclose()
    await db.close()
    await engine.dispose()


@pytest.mark.asyncio
async def test_api_endpoints_accept_multiple_projects_in_query_and_body(env):
    client = env["client"]
    p1, p2, p3, _ = env["projects"]
    hdr = _headers(KEY_FULL)

    # /projects with project_ids=1,2 and repeated project_id
    r1 = await client.get(f"/api/v1/projects?project_ids={p1.id},{p2.id}", headers=hdr)
    assert r1.status_code == 200, r1.text
    assert [p["name"] for p in r1.json()["projects"]] == ["Alpha", "Beta"]

    r2 = await client.get(f"/api/v1/projects?project_id={p1.id}&project_id={p3.id}", headers=hdr)
    assert r2.status_code == 200
    assert [p["name"] for p in r2.json()["projects"]] == ["Alpha", "Gamma"]

    # /tickets with multiple project IDs
    rt = await client.get(f"/api/v1/tickets?project_ids={p1.id},{p2.id}&sort=id", headers=hdr)
    assert rt.status_code == 200
    assert [t["ticket_number"] for t in rt.json()["tickets"]] == ["TKT-2026-40001", "TKT-2026-40002"]

    # /tasks with multiple project IDs
    rk = await client.get(f"/api/v1/tasks?project_id={p2.id},{p3.id}", headers=hdr)
    assert rk.status_code == 200
    assert [k["title"] for k in rk.json()["tasks"]] == ["Beta done", "Gamma done"]

    # /time-entries with multiple project IDs
    re_ = await client.get(f"/api/v1/time-entries?project_ids={p1.id},{p2.id}", headers=hdr)
    assert re_.status_code == 200
    kinds = sorted(e["kind"] for e in re_.json()["entries"])
    assert kinds == ["manual", "task", "ticket"]

    # Invalid project_ids -> 400
    bad = await client.get("/api/v1/tickets?project_ids=1,oops", headers=hdr)
    assert bad.status_code == 400

    # /tasks/archive-done with multiple project_ids in JSON body
    arch = await client.post(
        "/api/v1/tasks/archive-done",
        json={"project_ids": [p1.id, p2.id]},
        headers=hdr,
    )
    assert arch.status_code == 200, arch.text
    assert arch.json()["archived_count"] == 2
    remaining = await client.get("/api/v1/tasks", headers=hdr)
    unarchived = [k["title"] for k in remaining.json()["tasks"] if not k["is_archived"]]
    assert unarchived == ["Gamma done"]


@pytest.mark.asyncio
async def test_api_key_scoped_to_multiple_projects_enforces_isolation(env):
    client = env["client"]
    p1, p2, p3, _ = env["projects"]
    _, _, k3 = env["tasks"]
    hdr = _headers(KEY_MULTI_PROJ)

    me = (await client.get("/api/v1/me", headers=hdr)).json()
    assert me["allowed_project_ids"] == [p1.id, p2.id]

    # Only Alpha and Beta are visible
    projs = (await client.get("/api/v1/projects", headers=hdr)).json()["projects"]
    assert [p["name"] for p in projs] == ["Alpha", "Beta"]

    # Requesting Gamma (p3) narrows to empty rather than widening
    narrowed = (await client.get(f"/api/v1/projects?project_ids={p2.id},{p3.id}", headers=hdr)).json()["projects"]
    assert [p["name"] for p in narrowed] == ["Beta"]

    # Tasks & archive isolation
    tasks = (await client.get("/api/v1/tasks", headers=hdr)).json()["tasks"]
    assert [t["title"] for t in tasks] == ["Alpha done", "Beta done"]
    assert (await client.post(f"/api/v1/tasks/{k3.id}/archive", headers=hdr)).status_code == 404

    # Tickets & comments isolation
    tickets = (await client.get("/api/v1/tickets?sort=id", headers=hdr)).json()["tickets"]
    assert [t["ticket_number"] for t in tickets] == ["TKT-2026-40001", "TKT-2026-40002"]
    assert (await client.get("/api/v1/tickets/TKT-2026-40003", headers=hdr)).status_code == 404
    assert (await client.get("/api/v1/tickets/TKT-2026-40004", headers=hdr)).status_code == 404
    comments = (await client.get("/api/v1/comments", headers=hdr)).json()["comments"]
    assert [c["body"] for c in comments] == ["Alpha note", "Beta note"]

    # Overview projects filtered to allowed_project_ids
    ov = (await client.get("/api/v1/overview", headers=hdr)).json()
    assert [p["name"] for p in ov["projects"]] == ["Alpha", "Beta"]

    # Time entries exclude Gamma
    entries = (await client.get("/api/v1/time-entries", headers=hdr)).json()["entries"]
    for e in entries:
        if e["ticket"]:
            assert e["ticket"]["ticket_number"] != "TKT-2026-40003"
        if e["task"]:
            assert e["task"]["project_id"] in {p1.id, p2.id}

    # Creating tickets: >1 allowed projects requires in-scope project_id; 1 allowed auto-fills
    assert (await client.post("/api/v1/tickets", json={"subject": "Missing proj"}, headers=hdr)).status_code == 403
    assert (await client.post("/api/v1/tickets", json={"subject": "Wrong proj", "project_id": p3.id}, headers=hdr)).status_code == 403
    ok = await client.post("/api/v1/tickets", json={"subject": "Beta API", "project_id": p2.id}, headers=hdr)
    assert ok.status_code == 201, ok.text
    detail = (await client.get(f"/api/v1/tickets/{ok.json()['ticket_number']}", headers=hdr)).json()
    assert detail["project"]["id"] == p2.id

    one_auto = await client.post("/api/v1/tickets", json={"subject": "Alpha auto"}, headers=_headers(KEY_ONE_PROJ))
    assert one_auto.status_code == 201
    one_detail = (await client.get(f"/api/v1/tickets/{one_auto.json()['ticket_number']}", headers=_headers(KEY_ONE_PROJ))).json()
    assert one_detail["project"]["id"] == p1.id

    # Combined company + project lock requires BOTH
    co_tickets = (await client.get("/api/v1/tickets", headers=_headers(KEY_CO_AND_PROJ))).json()["tickets"]
    assert [t["ticket_number"] for t in co_tickets] == ["TKT-2026-40001"]


@pytest.mark.asyncio
async def test_multiple_api_keys_for_same_project_receive_webhooks_and_share_access(env):
    db = env["db"]
    ws = env["ws"]
    p1, p2, p3, _ = env["projects"]
    t1, _, t3, _ = env["tickets"]

    sent = []

    async def capture(url, headers, body):
        sent.append(url)

    k_a = _key(
        "cem_mp_shared_a0123456789", ws.id, "Key A",
        scopes="tickets:read", allowed_project_ids=f"{p1.id},{p2.id}",
        webhook_url="https://hooks.partner.test/a", webhook_secret="sec-a",
    )
    k_b = _key(
        "cem_mp_shared_b0123456789", ws.id, "Key B",
        scopes="tickets:read", allowed_project_ids=f"{p1.id},{p3.id}",
        webhook_url="https://hooks.partner.test/b", webhook_secret="sec-b",
    )
    db.add_all([k_a, k_b])
    await db.commit()

    def public_resolver(host, port):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    await api_webhooks.dispatch_ticket_webhook(
        db, ws.id, "ticket.updated", t1, sender=capture, resolver=public_resolver
    )
    assert sorted(sent) == ["https://hooks.partner.test/a", "https://hooks.partner.test/b"]

    sent.clear()
    await api_webhooks.dispatch_ticket_webhook(
        db, ws.id, "ticket.updated", t3, sender=capture, resolver=public_resolver
    )
    assert sent == ["https://hooks.partner.test/b"]


@pytest.mark.asyncio
async def test_admin_ui_create_and_update_multi_project_api_keys(env):
    client = env["client"]
    db = env["db"]
    p1, p2, p3, p_other = env["projects"]

    page = await client.get("/web/admin/api-keys")
    assert page.status_code == 200
    assert 'name="allowed_project_ids"' in page.text
    assert "Alpha" in page.text and "Beta" in page.text and "Foreign Project" not in page.text

    # Create key bound to 2 projects
    created = await client.post(
        "/web/admin/api-keys/create",
        data={
            "name": "Two Projects Key",
            "access_mode": "scoped",
            "scopes": ["projects:read", "tasks:read"],
            "allowed_project_ids": [str(p1.id), str(p2.id)],
        },
        follow_redirects=False,
    )
    assert created.status_code == 303

    key = (await db.execute(select(APIKey).where(APIKey.name == "Two Projects Key"))).scalar_one()
    assert key.allowed_project_ids == f"{p1.id},{p2.id}"

    # Page renders project badges & checked boxes
    refreshed = await client.get("/web/admin/api-keys")
    assert refreshed.status_code == 200
    assert "Project: Alpha" in refreshed.text
    assert "Project: Beta" in refreshed.text

    # Update to 3 projects, then reject foreign project ID
    updated = await client.post(
        f"/web/admin/api-keys/{key.id}/update",
        data={
            "name": "Two Projects Key",
            "access_mode": "scoped",
            "scopes": ["projects:read"],
            "allowed_project_ids": [str(p1.id), str(p3.id)],
        },
        follow_redirects=False,
    )
    assert updated.status_code == 303
    await db.refresh(key)
    assert key.allowed_project_ids == f"{p1.id},{p3.id}"

    bad = await client.post(
        f"/web/admin/api-keys/{key.id}/update",
        data={
            "name": "Two Projects Key",
            "access_mode": "scoped",
            "scopes": ["projects:read"],
            "allowed_project_ids": [str(p_other.id)],
        },
        follow_redirects=False,
    )
    assert bad.status_code == 303
    await db.refresh(key)
    assert key.allowed_project_ids == f"{p1.id},{p3.id}"


@pytest.mark.asyncio
async def test_admin_ui_create_and_update_multi_company_api_keys(env):
    client = env["client"]
    db = env["db"]

    # 1. The form offers company tick boxes
    page = await client.get("/web/admin/api-keys")
    assert page.status_code == 200
    assert 'name="allowed_companies"' in page.text

    # 2. Create a key locked to several companies (ticked + typed)
    created = await client.post(
        "/web/admin/api-keys/create",
        data={
            "name": "Two Companies Key",
            "access_mode": "scoped",
            "scopes": ["tickets:read"],
            "allowed_companies": ["Mobilis", "Acme Corp"],
            "allowed_company": "Other Co, mobilis",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303

    # 3. Ticked names first, then typed ones; case-insensitive dedupe
    key = (await db.execute(select(APIKey).where(APIKey.name == "Two Companies Key"))).scalar_one()
    assert key.allowed_company == "Mobilis, Acme Corp, Other Co"

    # The edit form renders with the lock shown and every configured name kept
    shown = await client.get("/web/admin/api-keys")
    assert shown.status_code == 200
    assert "Locked to: Mobilis, Acme Corp, Other Co" in shown.text
    # "Mobilis" is a known company, so it comes back ticked; unknown names stay typed
    assert re.search(r'name="allowed_companies" value="Mobilis"\s+id="edit-%d-company-\d+"\s+checked' % key.id, shown.text)
    assert not re.search(r'name="allowed_companies" value="Acme"\s+id="edit-%d-company-\d+"\s+checked' % key.id, shown.text)
    assert 'value="Acme Corp, Other Co"' in shown.text

    # 4. Untick some companies
    updated = await client.post(
        f"/web/admin/api-keys/{key.id}/update",
        data={
            "name": "Two Companies Key",
            "access_mode": "scoped",
            "scopes": ["tickets:read"],
            "allowed_companies": ["Acme Corp"],
            "allowed_company": "",
        },
        follow_redirects=False,
    )
    assert updated.status_code == 303
    await db.refresh(key)
    assert key.allowed_company == "Acme Corp"

    # 5. Untick everything: no company lock
    cleared = await client.post(
        f"/web/admin/api-keys/{key.id}/update",
        data={
            "name": "Two Companies Key",
            "access_mode": "scoped",
            "scopes": ["tickets:read"],
            "allowed_company": "",
        },
        follow_redirects=False,
    )
    assert cleared.status_code == 303
    await db.refresh(key)
    assert key.allowed_company is None


def test_merge_company_selection_dedupes_and_keeps_order():
    merge = web._merge_company_selection
    assert merge([], "") == ""
    assert merge(["Mobilis", "Acme"], "mobilis, ACME , Other ,") == "Mobilis, Acme, Other"
    assert merge([], " Mobilis , Acme ") == "Mobilis, Acme"
    assert merge(None, None) == ""


@pytest.mark.asyncio
async def test_api_key_locked_to_several_companies_sees_only_those(env):
    client = env["client"]
    db = env["db"]
    ws = env["ws"]
    raw_both = "cem_mp_cocos0123456789abc"
    raw_acme = "cem_mp_acme0123456789abcd"
    db.add_all([
        _key(raw_both, ws.id, "Mobilis+Acme", scopes="tickets:read", allowed_company="Mobilis, Acme"),
        _key(raw_acme, ws.id, "Acme only", scopes="tickets:read", allowed_company="Acme"),
    ])
    await db.commit()

    both = (await client.get("/api/v1/tickets?sort=id", headers=_headers(raw_both))).json()["tickets"]
    assert sorted(t["ticket_number"] for t in both) == [
        "TKT-2026-40001", "TKT-2026-40002", "TKT-2026-40003", "TKT-2026-40004",
    ]
    acme = (await client.get("/api/v1/tickets?sort=id", headers=_headers(raw_acme))).json()["tickets"]
    assert [t["ticket_number"] for t in acme] == ["TKT-2026-40002"]
    assert (await client.get("/api/v1/tickets/TKT-2026-40001", headers=_headers(raw_acme))).status_code == 404
