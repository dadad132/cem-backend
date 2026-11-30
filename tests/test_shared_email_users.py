"""Admins can create and edit users who share an email address as long as usernames differ."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import SQLModel

from app.api.routes.auth import LoginRequest, login as api_login, signup as api_signup
from app.core.security import get_password_hash
from app.models.project import Project
from app.models.project_member import ProjectMember
from app.models.ticket import Ticket
from app.models.user import User, UserCreate
from app.models.workspace import Workspace
from app.web.routes import (
    templates,
    web_admin_create_user_post,
    web_admin_edit_user,
    web_invite_user,
    web_login_post,
    web_profile_complete_post,
    web_profile_post,
    web_project_members_add,
    web_tickets_track_submit,
)


async def _seed(path):
    import app.models  # noqa: F401  (registers every model)

    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    db = AsyncSession(engine, expire_on_commit=False, autoflush=False)
    acme = Workspace(name="Acme")
    db.add(acme)
    await db.flush()
    admin = User(
        username="ada",
        hashed_password=get_password_hash("Admin1"),
        full_name="Ada Admin",
        email="ada@acme.test",
        is_admin=True,
        can_see_all_tickets=True,
        workspace_id=acme.id,
        profile_completed=True,
        email_verified=True,
    )
    db.add(admin)
    await db.commit()
    return engine, db, acme, admin


def _request(user=None, path="/web/admin/users/create"):
    session = {"user_id": user.id} if user else {}
    return SimpleNamespace(
        session=session,
        state=SimpleNamespace(),
        url=SimpleNamespace(path=path),
        query_params={},
    )


@pytest.mark.asyncio
async def test_admin_can_create_multiple_users_sharing_an_email(tmp_path):
    engine, db, _, admin = await _seed(tmp_path / "shared_create.db")
    try:
        r1 = await web_admin_create_user_post(
            _request(admin),
            username="  tech.one ",
            password="Password1",
            full_name="Alice Support",
            email="support@acme.test",
            display_name="Alice",
            is_admin=False,
            ticket_access="all",
            project_ids=[],
            db=db,
        )
        assert r1.status_code == 200

        r2 = await web_admin_create_user_post(
            _request(admin),
            username="tech.two",
            password="Password2",
            full_name="Bob Support",
            email="support@acme.test",
            display_name="Bob",
            is_admin=False,
            ticket_access="projects",
            project_ids=[],
            db=db,
        )
        assert r2.status_code == 200

        users = (
            await db.execute(
                select(User).where(User.email == "support@acme.test").order_by(User.username)
            )
        ).scalars().all()
        assert [(u.username, u.display_name, u.full_name, u.email) for u in users] == [
            ("tech.one", "Alice", "Alice Support", "support@acme.test"),
            ("tech.two", "Bob", "Bob Support", "support@acme.test"),
        ]

        # Both accounts can sign in independently using their own usernames
        req1 = _request(path="/web/login")
        login1 = await web_login_post(req1, username="tech.one", password="Password1", next_url=None, db=db)
        assert login1.status_code == 303
        assert req1.session["user_id"] == users[0].id

        req2 = _request(path="/web/login")
        login2 = await web_login_post(req2, username="tech.two", password="Password2", next_url=None, db=db)
        assert login2.status_code == 303
        assert req2.session["user_id"] == users[1].id
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_admin_create_user_still_rejects_duplicate_or_blank_username(tmp_path):
    engine, db, _, admin = await _seed(tmp_path / "dup_username.db")
    try:
        dup = await web_admin_create_user_post(
            _request(admin),
            username="ada",
            password="Password1",
            full_name="Another Ada",
            email="other@acme.test",
            display_name="Ada 2",
            is_admin=False,
            ticket_access="all",
            project_ids=[],
            db=db,
        )
        assert dup.status_code == 400
        assert b"Username already taken" in dup.body

        blank = await web_admin_create_user_post(
            _request(admin),
            username="   ",
            password="Password1",
            full_name="Blank User",
            email="blank@acme.test",
            display_name="Blank",
            is_admin=False,
            ticket_access="all",
            project_ids=[],
            db=db,
        )
        assert blank.status_code == 400
        assert b"Username is required" in blank.body
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_admin_can_edit_user_to_share_email(tmp_path):
    engine, db, acme, admin = await _seed(tmp_path / "shared_edit.db")
    try:
        tech = User(
            username="tech1",
            hashed_password=get_password_hash("Old123"),
            full_name="Tech One",
            email="tech1@acme.test",
            workspace_id=acme.id,
        )
        db.add(tech)
        await db.commit()

        res = await web_admin_edit_user(
            _request(admin, path=f"/web/admin/users/{tech.id}/edit"),
            tech.id,
            username="tech1",
            display_name="T1",
            full_name="Tech One",
            email=admin.email,
            new_password="",
            db=db,
        )
        assert res.status_code == 200
        assert json.loads(res.body) == {"ok": True}
        await db.refresh(tech)
        assert tech.email == admin.email
        assert tech.display_name == "T1"
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_users_sharing_email_can_save_and_complete_profile(tmp_path):
    engine, db, acme, _ = await _seed(tmp_path / "shared_profile.db")
    try:
        u1 = User(
            username="desk1",
            hashed_password="x",
            full_name="Desk One",
            email="desk@acme.test",
            workspace_id=acme.id,
            profile_completed=True,
        )
        u2 = User(
            username="desk2",
            hashed_password="x",
            full_name="Desk Two",
            email="desk@acme.test",
            workspace_id=acme.id,
            profile_completed=True,
        )
        u3 = User(
            username="desk3",
            hashed_password="x",
            full_name="",
            email=None,
            workspace_id=acme.id,
            profile_completed=False,
        )
        db.add_all([u1, u2, u3])
        await db.commit()

        # u1 updates their own profile while keeping the shared email (2+ other rows can match)
        r_prof = await web_profile_post(
            _request(u1, path="/web/profile"),
            full_name="Desk One Updated",
            email="desk@acme.test",
            preferred_meeting_platform=None,
            calendar_color="#10B981",
            mute_ticket_notifications=None,
            default_landing_page="/web/dashboard",
            db=db,
        )
        assert r_prof.status_code == 200
        await db.refresh(u1)
        assert u1.full_name == "Desk One Updated"
        assert u1.email == "desk@acme.test"

        # u3 completes their profile using the same shared email
        r_complete = await web_profile_complete_post(
            _request(u3, path="/web/profile/complete"),
            full_name="Desk Three",
            email="desk@acme.test",
            preferred_meeting_platform=None,
            db=db,
        )
        assert r_complete.status_code == 303
        await db.refresh(u3)
        assert u3.profile_completed is True
        assert u3.email == "desk@acme.test"
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_invite_user_allows_shared_email_with_unique_username(tmp_path):
    engine, db, _, admin = await _seed(tmp_path / "shared_invite.db")
    try:
        r1 = await web_invite_user(
            _request(admin, path="/web/users/invite"),
            email="shared@acme.test",
            full_name="First Shared",
            is_admin=False,
            ticket_access="all",
            project_ids=[],
            db=db,
        )
        assert r1.status_code == 200

        r2 = await web_invite_user(
            _request(admin, path="/web/users/invite"),
            email="shared@acme.test",
            full_name="Second Shared",
            is_admin=False,
            ticket_access="all",
            project_ids=[],
            db=db,
        )
        assert r2.status_code == 200

        users = (
            await db.execute(
                select(User).where(User.email == "shared@acme.test").order_by(User.username)
            )
        ).scalars().all()
        assert len(users) == 2
        assert len({u.username for u in users}) == 2
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_project_member_add_handles_shared_email_without_500(tmp_path):
    engine, db, acme, admin = await _seed(tmp_path / "shared_member.db")
    try:
        proj = Project(name="Helpdesk", owner_id=admin.id, workspace_id=acme.id)
        u1 = User(username="help1", hashed_password="x", full_name="Help One", email="help@acme.test", workspace_id=acme.id)
        u2 = User(username="help2", hashed_password="x", full_name="Help Two", email="help@acme.test", workspace_id=acme.id)
        solo = User(username="solo", hashed_password="x", full_name="Solo User", email="solo@acme.test", workspace_id=acme.id)
        db.add_all([proj, u1, u2, solo])
        await db.commit()

        # Ambiguous shared email gives a clear error instead of MultipleResultsFound
        req_amb = _request(admin, path=f"/web/projects/{proj.id}/members/add")
        r_amb = await web_project_members_add(req_amb, proj.id, user_identifier="help@acme.test", db=db)
        assert r_amb.status_code == 303
        assert "username" in req_amb.session.get("error_message", "").lower()

        # Username adds the exact user cleanly
        req_user = _request(admin, path=f"/web/projects/{proj.id}/members/add")
        r_user = await web_project_members_add(req_user, proj.id, user_identifier="help2", db=db)
        assert r_user.status_code == 303
        assert "success_message" in req_user.session

        # Unique email still works
        req_solo = _request(admin, path=f"/web/projects/{proj.id}/members/add")
        r_solo = await web_project_members_add(req_solo, proj.id, user_identifier="solo@acme.test", db=db)
        assert r_solo.status_code == 303
        assert "success_message" in req_solo.session

        member_ids = set(
            (await db.execute(select(ProjectMember.user_id).where(ProjectMember.project_id == proj.id))).scalars().all()
        )
        assert member_ids == {u2.id, solo.id}
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_api_auth_handles_shared_email_cleanly(tmp_path):
    engine, db, acme, _ = await _seed(tmp_path / "shared_api_auth.db")
    try:
        u1 = User(
            username="api1",
            hashed_password=get_password_hash("Secret1"),
            full_name="API One",
            email="shared@acme.test",
            workspace_id=acme.id,
        )
        u2 = User(
            username="api2",
            hashed_password=get_password_hash("Secret2"),
            full_name="API Two",
            email="shared@acme.test",
            workspace_id=acme.id,
        )
        db.add_all([u1, u2])
        await db.commit()

        # Logging in with ambiguous shared email returns 400 (never 500 MultipleResultsFound)
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            await api_login(LoginRequest(email="shared@acme.test", password="Secret1"), db=db)
        assert exc.value.status_code == 400
        assert "username" in exc.value.detail.lower()

        # Logging in with username works cleanly (both the dedicated field and
        # the legacy email field are accepted)
        tokens = await api_login(LoginRequest(email="api2", password="Secret2"), db=db)
        assert tokens.access_token and tokens.refresh_token
        tokens = await api_login(LoginRequest(username="  api2  ", password="Secret2"), db=db)
        assert tokens.access_token and tokens.refresh_token

        # A whitespace-only username must not mask a usable email identifier
        tokens = await api_login(LoginRequest(username="   ", email="ada@acme.test", password="Admin1"), db=db)
        assert tokens.access_token and tokens.refresh_token

        # Public API signup still rejects an already-used email without crashing on multiple rows
        with pytest.raises(HTTPException) as signup_exc:
            await api_signup(UserCreate(email="shared@acme.test", password="Password1", full_name="Dup"), db=db)
        assert signup_exc.value.status_code == 400
    finally:
        await db.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_shared_email_cannot_verify_another_workspaces_ticket(tmp_path):
    """A shared email must not become cross-workspace ticket-tracking access."""
    engine, db, acme, _ = await _seed(tmp_path / "shared_track.db")
    try:
        other = Workspace(name="Other")
        db.add(other)
        await db.flush()
        victim = User(
            username="victim", hashed_password="x", full_name="Victim",
            email="shared@acme.test", workspace_id=other.id,
        )
        attacker = User(
            username="attacker", hashed_password="x", full_name="Attacker",
            email="shared@acme.test", workspace_id=acme.id, profile_completed=True,
        )
        teammate = User(
            username="teammate", hashed_password="x", full_name="Teammate",
            email="team@acme.test", workspace_id=acme.id, profile_completed=True,
        )
        own_user = User(
            username="owner", hashed_password="x", full_name="Owner",
            email="own@acme.test", workspace_id=acme.id, profile_completed=True,
        )
        db.add_all([victim, attacker, teammate, own_user])
        await db.flush()
        foreign_ticket = Ticket(
            ticket_number="TKT-FOREIGN", subject="Foreign ticket",
            workspace_id=other.id, created_by_id=victim.id,
        )
        own_ticket = Ticket(
            ticket_number="TKT-OWN", subject="Own ticket",
            workspace_id=acme.id, created_by_id=own_user.id,
        )
        guest_ticket = Ticket(
            ticket_number="TKT-GUEST", subject="Guest ticket",
            workspace_id=other.id, guest_email="guest@other.test",
        )
        db.add_all([foreign_ticket, own_ticket, guest_ticket])
        await db.commit()

        # Logged-in attacker cannot use the victim's shared email across workspaces.
        req_attack = _request(attacker, path="/web/tickets/track")
        res = await web_tickets_track_submit(
            req_attack, ticket_number="TKT-FOREIGN", email="shared@acme.test", db=db
        )
        assert res.status_code == 303
        assert "does not match" in req_attack.session.get("error_message", "")
        assert "TKT-FOREIGN" not in req_attack.session.get("verified_tickets", [])

        # A teammate can still verify a ticket from their own workspace by email.
        req_own = _request(teammate, path="/web/tickets/track")
        await web_tickets_track_submit(
            req_own, ticket_number="TKT-OWN", email="own@acme.test", db=db
        )
        assert "TKT-OWN" in req_own.session.get("verified_tickets", [])

        # Anonymous guest tracking by guest email still works cross-workspace.
        req_guest = _request(path="/web/tickets/track")
        await web_tickets_track_submit(
            req_guest, ticket_number="TKT-GUEST", email="guest@other.test", db=db
        )
        assert "TKT-GUEST" in req_guest.session.get("verified_tickets", [])
    finally:
        await db.close()
        await engine.dispose()


def test_create_user_template_mentions_shared_email():
    admin = User(id=1, username="ada", hashed_password="x", full_name="Ada", is_admin=True)
    req = SimpleNamespace(url=SimpleNamespace(path="/web/admin/users/create"), session={"user_id": 1})
    html = templates.env.get_template("admin/create_user.html").render(
        request=req, user=admin, access_projects=[], error=None, success=None
    )
    assert "share" in html.lower()
