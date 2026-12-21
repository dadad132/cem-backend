"""POST /api/v1/tickets: API keys can create tickets.

A client that probes OPTIONS or an unsupported method used to see
Allow: GET only, because GET and POST are separate routes. These tests
cover discovery, happy-path creation, scopes, project/company locks,
and validation.
"""
from __future__ import annotations

import hashlib
from datetime import datetime

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel, select

from app.api.routes import external
from app.core.database import get_session
from app.models.api_key import APIKey
from app.models.project import Project
from app.models.ticket import Ticket, TicketHistory
from app.models.user import User
from app.models.workspace import Workspace

KEY_FULL = "cem_fullcreate0123456789"
KEY_STAR = "cem_starcreate0123456789"
KEY_CREATE = "cem_createonly012345678"
KEY_READ = "cem_readonlycreate012345"
KEY_COMPANY = "cem_companycreate0123456"
KEY_PROJECT = "cem_projectcreate0123456"


def _key(raw: str, workspace_id: int, name: str, **fields) -> APIKey:
    return APIKey(
        workspace_id=workspace_id, name=name, key_prefix=raw[:12],
        key_hash=hashlib.sha256(raw.encode()).hexdigest(), **fields,
    )


def _headers(key: str) -> dict:
    return {"X-API-Key": key}


@pytest_asyncio.fixture
async def api(tmp_path):
    import app.models  # noqa: F401

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'create.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    db = AsyncSession(engine, expire_on_commit=False, autoflush=False)
    acme, other = Workspace(name="Acme", timezone="UTC"), Workspace(name="Other Co")
    db.add_all([acme, other])
    await db.flush()
    admin = User(username="ada", hashed_password="x", is_admin=True, workspace_id=acme.id)
    db.add(admin)
    await db.flush()
    alpha = Project(name="Alpha", workspace_id=acme.id, owner_id=admin.id)
    beta = Project(name="Beta", workspace_id=acme.id, owner_id=admin.id)
    foreign = Project(name="Foreign", workspace_id=other.id, owner_id=admin.id)
    db.add_all([alpha, beta, foreign])
    await db.flush()
    db.add_all([
        _key(KEY_FULL, acme.id, "Full"),
        _key(KEY_STAR, acme.id, "Star", scopes="*"),
        _key(KEY_CREATE, acme.id, "Create", scopes="tickets:create"),
        _key(KEY_READ, acme.id, "Read", scopes="tickets:read"),
        _key(KEY_COMPANY, acme.id, "Mobilis", scopes="tickets:read,tickets:create",
             allowed_company="Mobilis"),
        _key(KEY_PROJECT, acme.id, "Alpha+Beta", scopes="tickets:read,tickets:create",
             allowed_project_ids=f"{alpha.id},{beta.id}"),
    ])
    await db.commit()

    app = FastAPI()
    app.include_router(external.router, prefix="/api")

    async def session():
        async with AsyncSession(engine, expire_on_commit=False) as s:
            yield s

    app.dependency_overrides[get_session] = session
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    yield client, db, acme, {"alpha": alpha, "beta": beta, "foreign": foreign}
    await client.aclose()
    await db.close()
    await engine.dispose()


@pytest.mark.asyncio
async def test_options_and_unsupported_methods_advertise_post(api):
    client, *_ = api
    options = await client.options("/api/v1/tickets")
    assert options.status_code == 204
    allow = {part.strip() for part in options.headers["allow"].split(",")}
    assert allow >= {"GET", "POST"}

    put = await client.put("/api/v1/tickets", json={"subject": "Nope"})
    assert put.status_code == 405
    put_allow = {part.strip() for part in put.headers["allow"].split(",")}
    assert put_allow >= {"GET", "POST"}


@pytest.mark.asyncio
async def test_create_with_required_subject_only(api):
    client, db, *_ = api
    response = await client.post(
        "/api/v1/tickets", headers=_headers(KEY_FULL), json={"subject": "Printer jam"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    year = datetime.utcnow().year
    assert body["ticket_number"].startswith(f"TKT-{year}-")
    assert body["subject"] == "Printer jam"
    assert body["status"] == "open"
    assert body["priority"] == "medium"
    assert body["category"] == "general"
    assert body["origin"] == "system"
    assert body["created_by"]["type"] == "system"

    ticket = (await db.execute(
        select(Ticket).where(Ticket.ticket_number == body["ticket_number"])
    )).scalar_one()
    assert ticket.is_guest is True
    assert ticket.status == "open"
    history = (await db.execute(
        select(TicketHistory).where(TicketHistory.ticket_id == ticket.id)
    )).scalars().all()
    assert [(h.action, h.new_value) for h in history] == [("created", "api")]

    listed = await client.get(
        f"/api/v1/tickets/{body['ticket_number']}", headers=_headers(KEY_FULL),
    )
    assert listed.status_code == 200
    assert listed.json()["subject"] == "Printer jam"


@pytest.mark.asyncio
async def test_create_with_optional_fields(api):
    client, _, _, projects = api
    payload = {
        "subject": "VPN down",
        "description": "Cannot reach the office VPN",
        "priority": "high",
        "category": "support",
        "guest_name": "Jane",
        "guest_surname": "Botha",
        "guest_email": "jane@mobilis.test",
        "guest_phone": "0820000000",
        "guest_company": "Mobilis",
        "guest_branch": "Durban",
        "guest_office_number": "031 555 0100",
        "project_id": projects["alpha"].id,
        "external_ref": "MOB-42",
    }
    response = await client.post("/api/v1/tickets", headers=_headers(KEY_FULL), json=payload)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["description"] == payload["description"]
    assert body["priority"] == "high"
    assert body["category"] == "support"
    assert body["guest_name"] == "Jane"
    assert body["guest_email"] == "jane@mobilis.test"
    assert body["guest_company"] == "Mobilis"
    assert body["external_ref"] == "MOB-42"
    assert body["project"]["id"] == projects["alpha"].id
    assert body["customer"]["company"] == "Mobilis"
    assert body["customer"]["branch"] == "Durban"
    assert body["customer"]["office_number"] == "031 555 0100"


@pytest.mark.asyncio
async def test_star_and_create_scopes_can_create_read_only_cannot(api):
    client, *_ = api
    for key in (KEY_STAR, KEY_CREATE, KEY_FULL):
        response = await client.post(
            "/api/v1/tickets", headers=_headers(key), json={"subject": f"From {key[-4:]}"},
        )
        assert response.status_code == 201, (key, response.text)

    denied = await client.post(
        "/api/v1/tickets", headers=_headers(KEY_READ), json={"subject": "Read only"},
    )
    assert denied.status_code == 403
    assert denied.json()["detail"] == "API key lacks required scope: tickets:create"

    star_me = await client.get("/api/v1/me", headers=_headers(KEY_STAR))
    assert star_me.status_code == 200
    assert star_me.json()["scopes"] == ["*"]


@pytest.mark.asyncio
async def test_company_scope_autofills_and_rejects_other_clients(api):
    client, *_ = api
    made = await client.post(
        "/api/v1/tickets", headers=_headers(KEY_COMPANY), json={"subject": "Site visit"},
    )
    assert made.status_code == 201, made.text
    assert made.json()["guest_company"] == "Mobilis"

    refused = await client.post(
        "/api/v1/tickets", headers=_headers(KEY_COMPANY),
        json={"subject": "Not ours", "guest_company": "Acme"},
    )
    assert refused.status_code == 403
    assert refused.json()["detail"] == "API key is restricted to specific client/email scope"


@pytest.mark.asyncio
async def test_project_scope_requires_an_allowed_project(api):
    client, _, _, projects = api
    missing = await client.post(
        "/api/v1/tickets", headers=_headers(KEY_PROJECT), json={"subject": "No project"},
    )
    assert missing.status_code == 403
    assert missing.json()["detail"] == "API key is restricted to specific project scope"

    wrong = await client.post(
        "/api/v1/tickets", headers=_headers(KEY_PROJECT),
        json={"subject": "Foreign project", "project_id": projects["foreign"].id},
    )
    assert wrong.status_code in {403, 404}

    ok = await client.post(
        "/api/v1/tickets", headers=_headers(KEY_PROJECT),
        json={"subject": "Beta API", "project_id": projects["beta"].id},
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["project"]["id"] == projects["beta"].id

    unknown = await client.post(
        "/api/v1/tickets", headers=_headers(KEY_FULL),
        json={"subject": "Missing project", "project_id": 99999},
    )
    assert unknown.status_code == 404
    assert unknown.json()["detail"] == "Project not found"


@pytest.mark.asyncio
async def test_create_validation_errors(api):
    client, *_ = api
    headers = _headers(KEY_FULL)
    assert (await client.post("/api/v1/tickets", headers=headers, json={})).status_code == 422
    empty = await client.post("/api/v1/tickets", headers=headers, json={"subject": ""})
    assert empty.status_code == 422
    assert (await client.post(
        "/api/v1/tickets", headers=headers, json={"subject": "x", "priority": "asap"},
    )).status_code == 422
    assert (await client.post(
        "/api/v1/tickets", headers=headers, json={"subject": "x", "project_id": 0},
    )).status_code == 422
    assert (await client.post("/api/v1/tickets", json={"subject": "No key"})).status_code == 401
