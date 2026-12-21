"""
Public REST API — secured by API key.
External programs call these endpoints using the header:
    X-API-Key: cem_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

All responses are JSON.  Base path: /api/v1/

Times carry their offset. Times the system records (created, closed, a
comment written) are UTC, "+00:00". Times a person picks (a ticket's start
and end date) are the company's own wall-clock time, with its offset.

For a sync that only fetches what changed: GET /tickets?updated_since=...
counts any comment, status change, reassignment or timer as a change, and
returns the same fields as GET /tickets/{number}; add include=comments,
history,time_entries for those too, so no call per ticket is needed.
GET /comments pages through every ticket's comments, with since=... for
only the new ones.

Create a ticket with POST /tickets. The key needs tickets:create, or full
access (*). Only subject is required.

Finishing a task does not archive it: POST /tasks/{id}/archive or
POST /tasks/archive-done lets a bot move finished work out of the board.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field
from sqlalchemy import and_, exists, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select
from starlette.routing import Match

from app.core.api_scopes import (
    API_INTERNAL_NOTE_HISTORY_PREFIX,
    INTERNAL_NOTE_HISTORY_MARKERS,
    can_access_internal_comments,
    configured_values,
    has_project_filter,
    has_ticket_filter,
    parse_project_ids,
    parse_scopes,
    project_matches_key_scope,
    require_scope,
    resolve_include_internal,
    ticket_matches_key_scope,
    ticket_scope_sql_filter,
)
from app.core.api_webhooks import dispatch_ticket_webhook
from app.core.business_hours import calculate_business_hours
from app.core.clock import local_now, local_today, to_local, workspace_zone
from app.core.database import get_session
from app.core.team_overview import build_overview, project_counts
from app.core.work_timer import TICKET_DONE_STATUSES, stop_timer, worked_seconds
from app.models.api_key import APIKey
from app.models.assignment import Assignment
from app.models.company import Company
from app.models.enums import TaskStatus
from app.models.project import Project
from app.models.task import Task
from app.models.task_extensions import TaskTimeEntry, TimeLog
from app.models.ticket import Ticket, TicketComment, TicketHistory, TicketTimeEntry
from app.models.user import User
from app.models.workspace import Workspace


def _iter_routes(routes):
    for route in routes or ():
        nested = getattr(route, "routes", None)
        if nested:
            yield from _iter_routes(nested)
        else:
            yield route


def allowed_methods_for_scope(scope) -> list[str]:
    """Union of methods for every route matching this request path.

    FastAPI registers GET and POST /tickets as separate routes. Starlette's
    default 405 Allow header only reports the first partial match, so a client
    probing OPTIONS or PUT sees Allow: GET and concludes POST is missing.
    """
    path = scope.get("path") or ""
    methods: set[str] = set()
    app = scope.get("app")
    router = scope.get("router")
    candidates = []
    if app is not None:
        candidates.extend(getattr(app, "routes", []) or [])
    if router is not None:
        candidates.extend(getattr(router, "routes", []) or [])
    for route in _iter_routes(candidates):
        regex = getattr(route, "path_regex", None)
        route_methods = getattr(route, "methods", None)
        if regex is None or not route_methods:
            continue
        if regex.match(path):
            methods.update(method for method in route_methods if method != "HEAD")
    if methods:
        methods.add("OPTIONS")
    return sorted(methods)


class ExternalAPIRoute(APIRoute):
    """Return every allowed method on 405, not just the first matching route."""

    def matches(self, scope):
        match, child_scope = super().matches(scope)
        if match == Match.PARTIAL:
            allowed = allowed_methods_for_scope(scope)
            if allowed:
                child_scope = dict(child_scope)
                child_scope["cem_allowed_methods"] = allowed
        return match, child_scope

    async def handle(self, scope, receive, send):
        if self.methods and scope["method"] not in self.methods:
            allowed = scope.get("cem_allowed_methods") or allowed_methods_for_scope(scope)
            if not allowed:
                allowed = sorted(self.methods)
            headers = {"Allow": ", ".join(allowed)}
            raise HTTPException(status_code=405, detail="Method Not Allowed", headers=headers)
        await super().handle(scope, receive, send)


router = APIRouter(prefix="/v1", tags=["External API"], route_class=ExternalAPIRoute)
logger = logging.getLogger(__name__)

TICKET_INCLUDES = ("comments", "history", "time_entries")
BILLING_FIELDS = (("travel", "traveling"), ("labour_onsite", "labour_onsite"),
                  ("remote_labour", "remote_labour"), ("equipment", "equipment_used"))


# ---------------------------------------------------------------------------
# API-key dependency
# ---------------------------------------------------------------------------

async def require_api_key(
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    db: AsyncSession = Depends(get_session),
) -> tuple[APIKey, Workspace]:
    """Validate the X-API-Key header and return (api_key_row, workspace)."""
    if not x_api_key or not x_api_key.startswith("cem_"):
        raise HTTPException(status_code=401, detail="Invalid API key format")

    key_hash = hashlib.sha256(x_api_key.encode()).hexdigest()
    api_key = (
        await db.execute(select(APIKey).where(APIKey.key_hash == key_hash))
    ).scalar_one_or_none()

    if not api_key or not api_key.is_active:
        raise HTTPException(status_code=401, detail="API key not found or disabled")

    workspace = (
        await db.execute(select(Workspace).where(Workspace.id == api_key.workspace_id))
    ).scalar_one_or_none()

    if not workspace:
        raise HTTPException(status_code=401, detail="Workspace not found")

    # A dashboard calls every few seconds: note the use at most every few
    # minutes, rather than writing to the database on every call
    now = datetime.utcnow()
    if not api_key.last_used_at or now - api_key.last_used_at > timedelta(minutes=5):
        api_key.last_used_at = now
        await db.commit()

    return api_key, workspace


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

# Only the values the helpdesk knows: anything else would count as open forever
TicketStatusValue = Literal["open", "in_progress", "waiting", "resolved", "closed"]
TicketPriorityValue = Literal["low", "medium", "high", "urgent"]


class TicketCreateRequest(BaseModel):
    subject: str = Field(min_length=1, max_length=500)
    description: Optional[str] = Field(None, max_length=50000)
    priority: Optional[TicketPriorityValue] = "medium"
    category: Optional[str] = Field("general", max_length=50)
    guest_name: Optional[str] = Field(None, max_length=200)
    guest_surname: Optional[str] = Field(None, max_length=200)
    guest_email: Optional[str] = Field(None, max_length=254)
    guest_phone: Optional[str] = Field(None, max_length=50)
    guest_company: Optional[str] = Field(None, max_length=200)
    guest_branch: Optional[str] = Field(None, max_length=200)
    guest_office_number: Optional[str] = Field(None, max_length=100)
    # The partner's own work order / PABX reference, kept for two-way sync.
    external_ref: Optional[str] = Field(None, max_length=200)
    project_id: Optional[int] = Field(None, gt=0)


class TicketUpdateRequest(BaseModel):
    status: Optional[TicketStatusValue] = None
    priority: Optional[TicketPriorityValue] = None
    category: Optional[str] = Field(None, max_length=50)
    subject: Optional[str] = Field(None, min_length=1, max_length=500)
    description: Optional[str] = Field(None, max_length=50000)
    external_ref: Optional[str] = Field(None, max_length=200)
    closing_notes: Optional[str] = Field(None, max_length=10000)
    close_reason: Optional[str] = Field(None, max_length=10000)
    close_type: Optional[Literal["sla", "billable"]] = None
    billable_traveling: Optional[str] = Field(None, max_length=500)
    billable_labour_onsite: Optional[str] = Field(None, max_length=500)
    billable_remote_labour: Optional[str] = Field(None, max_length=500)
    billable_equipment_used: Optional[str] = Field(None, max_length=500)


class TicketCommentCreateRequest(BaseModel):
    body: str = Field(min_length=1, max_length=50000)
    author_name: Optional[str] = Field(None, max_length=200)
    is_internal: bool = False


class ArchiveDoneRequest(BaseModel):
    """Optional filters for the bot's 'archive everything finished' call."""
    project_id: Optional[int] = None
    project_ids: Optional[list[int]] = None
    older_than_days: Optional[int] = Field(None, ge=0)


def _parse_project_ids(
    project_id: Optional[list[str]] = None,
    project_ids: Optional[list[str]] = None,
) -> Optional[tuple[int, ...]]:
    """Parse repeated or comma-separated project ID query parameters."""
    raw_items = list(project_id or ()) + list(project_ids or ())
    if not raw_items:
        return None
    parsed: list[int] = []
    for item in raw_items:
        for part in str(item).split(","):
            token = part.strip()
            if not token:
                continue
            if not token.isdecimal() or int(token) <= 0:
                raise HTTPException(
                    status_code=400,
                    detail="project_id: provide positive integer project id(s), e.g. 1 or 1,2",
                )
            pid = int(token)
            if pid not in parsed:
                parsed.append(pid)
    return tuple(parsed) if parsed else None


def _effective_project_ids(
    api_key: APIKey,
    requested: Optional[tuple[int, ...]],
) -> Optional[tuple[int, ...]]:
    """Combine caller-requested project IDs with the API key's project lock."""
    allowed = parse_project_ids(getattr(api_key, "allowed_project_ids", None))
    if allowed is not None and requested is not None:
        return tuple(pid for pid in requested if pid in allowed)
    return allowed if allowed is not None else requested


# ---------------------------------------------------------------------------
# Times
# ---------------------------------------------------------------------------

def _utc(value) -> Optional[str]:
    """A time the system recorded (stored as UTC), with its offset."""
    if value is None:
        return None
    if isinstance(value, datetime):
        aware = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return aware.isoformat()
    return value.isoformat()


def _picked(value, zone) -> Optional[str]:
    """A time a person picked (an end date), stored as the company's local
    wall-clock time, with that zone's offset. A plain date stays a date."""
    if value is None:
        return None
    if not isinstance(value, datetime):
        return value.isoformat()
    if value.tzinfo is None:
        value = value.replace(tzinfo=zone) if zone is not None else value.astimezone()
    return value.isoformat()


def _since(value: Optional[str], name: str) -> Optional[datetime]:
    """An ISO 8601 time from a query string, as a stored (UTC) time. One
    without an offset is taken as UTC."""
    if not value:
        return None
    text = value.strip()
    if "T" in text:
        text = text.replace(" ", "+")      # a "+" not URL-encoded arrives as a space
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
        if moment.tzinfo is not None:
            moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError):  # (OverflowError: a time at the edge of the calendar)
        raise HTTPException(status_code=400,
                            detail=f"{name}: use an ISO 8601 time, like 2026-11-11T04:56:01Z")
    return moment


def _jsonable(value):
    """Datetimes and dates in a nested structure as ISO text (UTC)."""
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (datetime, date)):
        return _utc(value)
    return value


def _page(rows: list, total: int, limit: int, offset: int) -> dict:
    nxt = offset + len(rows)
    return {"total": total, "count": len(rows), "limit": limit, "offset": offset,
            "next_offset": nxt if nxt < total else None}


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------

async def _users(db: AsyncSession, workspace_id: int, extra_ids=()) -> dict:
    """{id: User} for the company, plus anyone else referred to by id."""
    users = {u.id: u for u in (await db.execute(
        select(User).where(User.workspace_id == workspace_id))).scalars().all()}
    missing = {i for i in extra_ids if i and i not in users}
    if missing:
        users.update({u.id: u for u in (await db.execute(
            select(User).where(User.id.in_(missing)))).scalars().all()})
    return users


def _person(users: dict, user_id) -> Optional[dict]:
    if not user_id:
        return None
    u = users.get(user_id)
    return {"id": user_id, "name": (u.shown_name or u.username) if u else None}


def _customer_name(t: Ticket) -> Optional[str]:
    return " ".join(p for p in (t.guest_name, t.guest_surname) if p) or t.guest_email or None


def _company_key(name) -> str:
    return " ".join((name or "").split()).casefold()


async def _company_ids(db: AsyncSession, workspace_id: int, names) -> dict:
    """{company name as typed on a ticket: CRM company id}. A ticket keeps
    its customer's company as text; it has an id only when a CRM company of
    the same name exists (ignoring case and spacing)."""
    wanted = {_company_key(n) for n in names if _company_key(n)}
    if not wanted:
        return {}
    found = {}
    for company_id, name in (await db.execute(
        select(Company.id, Company.name).where(Company.workspace_id == workspace_id)
        .order_by(Company.id.asc())
    )).all():
        key = _company_key(name)
        if key in wanted:
            found.setdefault(key, company_id)   # two of the same name: the first made
    return found


def _comment_item(c: TicketComment, users: dict, customer: Optional[str]) -> dict:
    return {
        "id": c.id,
        "author": ({"type": "staff", **_person(users, c.user_id)} if c.user_id
                   else {"type": "customer", "id": None, "name": customer}),
        "created_at": _utc(c.created_at),
        "is_internal": c.is_internal,
        "body": c.content,
    }


# ---------------------------------------------------------------------------
# Tickets
# ---------------------------------------------------------------------------

def _visible_history_filter():
    """History rows a key without private-note access is allowed to see."""
    return or_(
        TicketHistory.new_value.is_(None),
        ~or_(*(TicketHistory.new_value.startswith(marker)
               for marker in INTERNAL_NOTE_HISTORY_MARKERS)),
    )


async def _ticket_context(db: AsyncSession, workspace, tickets: list, include: set,
                          include_internal: bool, allow_internal: bool = True) -> dict:
    """Everything the ticket fields need, fetched once for a whole page."""
    ids = [t.id for t in tickets]
    ctx = {"first_reply": {}, "last_comment": {}, "history": {}, "worked": {},
           "entries": {}, "comments": {}, "projects": {}, "companies": {}}
    if not ids:
        ctx["users"] = {}
        return ctx
    ctx["companies"] = await _company_ids(db, workspace.id, {t.guest_company for t in tickets})

    # The first reply the customer saw: a staff comment that is not a private note
    for ticket_id, user_id, created in (await db.execute(
        select(TicketComment.ticket_id, TicketComment.user_id, TicketComment.created_at)
        .where(TicketComment.ticket_id.in_(ids), TicketComment.is_internal == False,
               TicketComment.user_id.is_not(None))
        .order_by(TicketComment.created_at.asc(), TicketComment.id.asc())
    )).all():
        ctx["first_reply"].setdefault(ticket_id, (created, user_id))
    # Activity timestamps must not reveal the existence or time of a private
    # note to a key that is not allowed to read internal comments.
    last_comments = select(TicketComment.ticket_id, func.max(TicketComment.created_at)).where(
        TicketComment.ticket_id.in_(ids))
    if not allow_internal:
        last_comments = last_comments.where(TicketComment.is_internal == False)  # noqa: E712
    for ticket_id, last in (await db.execute(
        last_comments.group_by(TicketComment.ticket_id)
    )).all():
        ctx["last_comment"][ticket_id] = last
    history_query = select(TicketHistory).where(TicketHistory.ticket_id.in_(ids))
    if not allow_internal:
        history_query = history_query.where(_visible_history_filter())
    for h in (await db.execute(
        history_query.order_by(TicketHistory.created_at.asc(), TicketHistory.id.asc())
    )).scalars().all():
        ctx["history"].setdefault(h.ticket_id, []).append(h)
    for e in (await db.execute(
        select(TicketTimeEntry).where(TicketTimeEntry.ticket_id.in_(ids))
        .order_by(TicketTimeEntry.started_at.asc())
    )).scalars().all():
        ctx["entries"].setdefault(e.ticket_id, []).append(e)
    now = datetime.utcnow()
    for ticket_id, entries in ctx["entries"].items():
        ctx["worked"][ticket_id] = worked_seconds(entries, now)
    if "comments" in include:
        query = select(TicketComment).where(TicketComment.ticket_id.in_(ids))
        if not include_internal:
            query = query.where(TicketComment.is_internal == False)
        for c in (await db.execute(
            query.order_by(TicketComment.created_at.asc(), TicketComment.id.asc())
        )).scalars().all():
            ctx["comments"].setdefault(c.ticket_id, []).append(c)

    project_ids = {t.related_project_id for t in tickets if t.related_project_id}
    if project_ids:
        ctx["projects"] = dict((await db.execute(
            select(Project.id, Project.name).where(Project.id.in_(project_ids))
        )).all())
    referred = set()
    for t in tickets:
        referred |= {t.assigned_to_id, t.created_by_id, t.closed_by_id}
    for rows in ctx["history"].values():
        for h in rows:
            referred.add(h.user_id)
            if h.action == "assigned":
                referred |= {int(v) for v in (h.old_value, h.new_value) if v and str(v).isdigit()}
    for rows in ctx["entries"].values():
        referred |= {e.user_id for e in rows}
    for rows in ctx["comments"].values():
        referred |= {c.user_id for c in rows}
    referred |= {uid for _, uid in ctx["first_reply"].values()}
    ctx["users"] = await _users(db, workspace.id, referred)
    return ctx


def _origin(t: Ticket, history: list) -> tuple:
    """(who created it, where it came from)."""
    if any(h.action == "created" and h.new_value == "api" for h in history):
        return {"type": "system", "id": None, "name": "API"}, "system"
    if t.created_by_id:
        return None, ("customer_request" if (t.is_guest or t.guest_name or t.guest_email
                                             or t.guest_company) else "internal")
    if t.is_guest:
        return {"type": "customer", "id": None, "name": _customer_name(t)}, "customer_request"
    return {"type": "system", "id": None, "name": None}, "system"


def _first_assigned(t: Ticket, history: list) -> Optional[datetime]:
    """When someone first held the ticket. A ticket given a technician as it
    was made (on the new-ticket form, or by an e-mail rule) has no
    "assigned" entry for that, so it was held from the moment it was made:
    its first reassignment starts from a person, or it has none and has
    someone now."""
    moves = [h for h in history if h.action == "assigned"]
    if (moves and str(moves[0].old_value or "").isdigit()) or (not moves and t.assigned_to_id):
        return t.created_at
    return next((h.created_at for h in moves if str(h.new_value or "").isdigit()), None)


def _history_item(h: TicketHistory, users: dict) -> dict:
    def value(v):
        if h.action == "assigned":
            return _person(users, int(v)) if v and str(v).isdigit() else None
        return v
    return {"id": h.id, "at": _utc(h.created_at), "by": _person(users, h.user_id),
            "action": h.action, "from": value(h.old_value), "to": value(h.new_value)}


def _ticket_to_dict(t: Ticket, ctx: Optional[dict] = None, zone=None, workspace=None,
                    include: frozenset = frozenset()) -> dict:
    data = {
        "id": t.id,
        "ticket_number": t.ticket_number,
        "subject": t.subject,
        "description": t.description,
        "status": t.status,
        "priority": t.priority,
        "category": t.category,
        "guest_name": t.guest_name,
        "guest_surname": t.guest_surname,
        "guest_email": t.guest_email,
        "guest_phone": t.guest_phone,
        "guest_company": t.guest_company,
        "external_ref": t.external_ref,
        "created_at": _utc(t.created_at),
        "closed_at": _utc(t.closed_at),
    }
    if ctx is None:
        return data
    users = ctx["users"]
    history = ctx["history"].get(t.id, [])
    creator, origin = _origin(t, history)
    if creator is None:
        creator = {"type": "staff", **_person(users, t.created_by_id)}
    first = ctx["first_reply"].get(t.id)
    first_hours = None
    if first and workspace is not None:
        first_hours = round(calculate_business_hours(
            to_local(t.created_at, zone), to_local(first[0], zone),
            workspace.business_hours_start or "07:30", workspace.business_hours_end or "16:00",
            workspace.business_hours_exclude_weekends), 2)
    first_assigned = _first_assigned(t, history)
    reopened = sum(1 for h in history if h.action == "status_changed"
                   and h.old_value in TICKET_DONE_STATUSES and h.new_value not in TICKET_DONE_STATUSES)
    activity = [t.updated_at, t.created_at, ctx["last_comment"].get(t.id),
                history[-1].created_at if history else None]
    entries = ctx["entries"].get(t.id, [])
    activity += [e.ended_at or e.started_at for e in entries]
    is_open = t.status not in TICKET_DONE_STATUSES and not t.is_archived
    data.update({
        "customer": {"name": t.guest_name, "surname": t.guest_surname, "email": t.guest_email,
                     "phone": t.guest_phone, "company": t.guest_company,
                     "company_id": ctx["companies"].get(_company_key(t.guest_company)),
                     "branch": t.guest_branch, "office_number": t.guest_office_number},
        "assigned_to": _person(users, t.assigned_to_id),
        "created_by": creator,
        "origin": origin,
        "updated_at": _utc(t.updated_at),
        "last_activity_at": _utc(max(a for a in activity if a)),
        "first_reply_at": _utc(first[0]) if first else None,
        "first_reply_by": _person(users, first[1]) if first else None,
        "first_reply_business_hours": first_hours,
        "first_assigned_at": _utc(first_assigned),
        "resolved_at": _utc(t.resolved_at),
        "closed_by": _person(users, t.closed_by_id),
        "close_reason": t.closing_notes or None,
        "coverage": t.close_type,                       # "sla", "billable", or null
        "start_date": _picked(t.scheduled_date, zone),
        "end_date": _picked(t.due_date, zone),
        "is_past_end_date": bool(is_open and t.due_date and t.due_date < local_now(zone)),
        "project": ({"id": t.related_project_id, "name": ctx["projects"].get(t.related_project_id)}
                    if t.related_project_id else None),
        "is_archived": t.is_archived,
        "reopened_count": reopened,
        "time_worked_seconds": ctx["worked"].get(t.id, 0),
        "billing": {
            "billable": {k: getattr(t, f"billable_{f}") for k, f in BILLING_FIELDS},
            "non_billable": {k: getattr(t, f"non_billable_{f}") for k, f in BILLING_FIELDS},
        },
    })
    if "comments" in include:
        customer = _customer_name(t)
        data["comments"] = [_comment_item(c, users, customer) for c in ctx["comments"].get(t.id, [])]
    if "history" in include:
        data["history"] = [_history_item(h, users) for h in history]
    if "time_entries" in include:
        now = datetime.utcnow()
        data["time_entries"] = [{
            "id": e.id, "user": _person(users, e.user_id), "started_at": _utc(e.started_at),
            "ended_at": _utc(e.ended_at), "running": e.ended_at is None,
            "seconds": int(((e.ended_at or now) - e.started_at).total_seconds()),
        } for e in entries]
    return data


def _includes(value: Optional[str]) -> frozenset:
    wanted = {p.strip() for p in (value or "").split(",") if p.strip()}
    unknown = wanted - set(TICKET_INCLUDES)
    if unknown:
        raise HTTPException(status_code=400,
                            detail=f"include: unknown {', '.join(sorted(unknown))}; "
                                   f"choose from {', '.join(TICKET_INCLUDES)}")
    return frozenset(wanted)


def _changed_since(since: datetime, allow_internal: bool = True):
    """A ticket with any activity since: an edit, a comment, a history entry
    (status, reassignment, priority), or a timer started or stopped. Internal
    notes only count as activity for keys allowed to read them."""
    comment_changed = [TicketComment.ticket_id == Ticket.id, TicketComment.created_at >= since]
    if not allow_internal:
        comment_changed.append(TicketComment.is_internal == False)  # noqa: E712
    history_changed = [TicketHistory.ticket_id == Ticket.id, TicketHistory.created_at >= since]
    if not allow_internal:
        history_changed.append(_visible_history_filter())
    return or_(
        Ticket.updated_at >= since, Ticket.created_at >= since,
        Ticket.closed_at >= since, Ticket.resolved_at >= since,
        exists().where(*comment_changed),
        exists().where(*history_changed),
        exists().where(TicketTimeEntry.ticket_id == Ticket.id,
                       or_(TicketTimeEntry.started_at >= since, TicketTimeEntry.ended_at >= since)),
    )


def _options_response(scope_methods: str) -> Response:
    return Response(status_code=204, headers={"Allow": scope_methods})


# ---------------------------------------------------------------------------
# OPTIONS / GET / POST /api/v1/tickets
# ---------------------------------------------------------------------------

@router.options("/tickets")
async def tickets_collection_options():
    """Advertise GET and POST so clients can discover ticket creation."""
    return _options_response("GET, POST, OPTIONS")


@router.get("/tickets")
async def list_tickets(
    status: Optional[str] = Query(None, description="Filter by status; several separated by commas"),
    priority: Optional[str] = Query(None, description="Filter by priority"),
    assigned_to: Optional[str] = Query(None, description="A user id, or 'none' for unassigned"),
    project_id: Optional[list[str]] = Query(None, description="Filter by one or more project IDs"),
    project_ids: Optional[list[str]] = Query(None, description="Filter by comma-separated or repeated project IDs"),
    guest_company: Optional[str] = Query(None, description="Only this client company"),
    guest_email: Optional[str] = Query(None, description="Only this client email address"),
    external_ref: Optional[str] = Query(None, description="Only this partner ticket reference"),
    updated_since: Optional[str] = Query(None, description="Only tickets with any activity since this time"),
    created_since: Optional[str] = Query(None, description="Only tickets created since this time"),
    include: Optional[str] = Query(None, description="comments,history,time_entries"),
    include_internal: Optional[bool] = Query(
        None,
        description="With include=comments: include private notes "
                    "(defaults to the key's allow_internal_comments setting)",
    ),
    sort: str = Query("-created_at", description="-created_at, created_at, id or -id"),
    limit: int = Query(50, ge=1, le=200, description="Max results"),
    offset: int = Query(0, ge=0, description="Skip N results"),
    auth=Depends(require_api_key),
    db: AsyncSession = Depends(get_session),
):
    """List tickets for your workspace, with the same fields as a single ticket."""
    api_key, workspace = auth
    require_scope(api_key, "tickets:read")
    allow_internal = can_access_internal_comments(api_key)
    include_internal = resolve_include_internal(api_key, include_internal)
    wanted = _includes(include)
    conditions = [Ticket.workspace_id == workspace.id]
    key_scope = ticket_scope_sql_filter(api_key)
    if key_scope is not None:
        conditions.append(key_scope)     # a caller filter can only narrow this
    if guest_company:
        conditions.append(func.lower(func.trim(Ticket.guest_company)) == guest_company.strip().lower())
    if guest_email:
        conditions.append(func.lower(func.trim(Ticket.guest_email)) == guest_email.strip().lower())
    if external_ref:
        conditions.append(Ticket.external_ref == external_ref.strip())
    if status:
        conditions.append(Ticket.status.in_([s.strip() for s in status.split(",") if s.strip()]))
    if priority:
        conditions.append(Ticket.priority == priority)
    if assigned_to:
        if assigned_to.strip().lower() == "none":
            conditions.append(Ticket.assigned_to_id.is_(None))
        elif assigned_to.strip().isdecimal():
            conditions.append(Ticket.assigned_to_id == int(assigned_to))
        else:
            raise HTTPException(status_code=400, detail="assigned_to: a user id, or 'none'")
    requested_projects = _parse_project_ids(project_id, project_ids)
    if requested_projects is not None:
        conditions.append(Ticket.related_project_id.in_(requested_projects))
    changed = _since(updated_since, "updated_since")
    if changed:
        conditions.append(_changed_since(changed, allow_internal))
    created = _since(created_since, "created_since")
    if created:
        conditions.append(Ticket.created_at >= created)
    order = {"-created_at": (Ticket.created_at.desc(), Ticket.id.desc()),
             "created_at": (Ticket.created_at.asc(), Ticket.id.asc()),
             "id": (Ticket.id.asc(),), "-id": (Ticket.id.desc(),)}.get(sort)
    if order is None:
        raise HTTPException(status_code=400, detail="sort: -created_at, created_at, id or -id")

    where = and_(*conditions)
    total = await db.scalar(select(func.count()).select_from(Ticket).where(where)) or 0
    tickets = (await db.execute(
        select(Ticket).where(where).order_by(*order).offset(offset).limit(limit)
    )).scalars().all()
    zone = workspace_zone(workspace)
    ctx = await _ticket_context(db, workspace, tickets, wanted, include_internal,
                                allow_internal=allow_internal)
    return JSONResponse({
        **_page(tickets, total, limit, offset),
        "timezone": workspace.timezone or None,
        "tickets": [_ticket_to_dict(t, ctx, zone, workspace, wanted) for t in tickets],
    })


# ---------------------------------------------------------------------------
# OPTIONS / GET / PATCH /api/v1/tickets/{ticket_number}
# ---------------------------------------------------------------------------

@router.options("/tickets/{ticket_number}")
async def ticket_detail_options(ticket_number: str):
    """Advertise GET and PATCH for a single ticket."""
    return _options_response("GET, PATCH, OPTIONS")


@router.get("/tickets/{ticket_number}")
async def get_ticket(
    ticket_number: str,
    include_internal: Optional[bool] = Query(
        None,
        description="Include private notes "
                    "(defaults to the key's allow_internal_comments setting)",
    ),
    auth=Depends(require_api_key),
    db: AsyncSession = Depends(get_session),
):
    """Get a single ticket by ticket number (e.g. TKT-2024-00001), with its
    comments, history and timer entries."""
    api_key, workspace = auth
    require_scope(api_key, "tickets:read")
    allow_internal = can_access_internal_comments(api_key)
    include_internal = resolve_include_internal(api_key, include_internal)
    ticket = (
        await db.execute(
            select(Ticket).where(
                Ticket.workspace_id == workspace.id,
                Ticket.ticket_number == ticket_number,
            )
        )
    ).scalar_one_or_none()
    # An out-of-scope ticket is indistinguishable from one that does not exist.
    if not ticket or not ticket_matches_key_scope(
        api_key, guest_company=ticket.guest_company, guest_email=ticket.guest_email,
        project_id=ticket.related_project_id,
    ):
        raise HTTPException(status_code=404, detail="Ticket not found")

    wanted = frozenset(TICKET_INCLUDES)
    ctx = await _ticket_context(db, workspace, [ticket], wanted, include_internal,
                                allow_internal=allow_internal)
    return JSONResponse(_ticket_to_dict(ticket, ctx, workspace_zone(workspace), workspace, wanted))


# ---------------------------------------------------------------------------
# POST /api/v1/tickets
# ---------------------------------------------------------------------------

@router.post("/tickets", status_code=201)
async def create_ticket(
    payload: TicketCreateRequest,
    auth=Depends(require_api_key),
    db: AsyncSession = Depends(get_session),
):
    """Create a new ticket in your workspace."""
    api_key, workspace = auth
    require_scope(api_key, "tickets:create")

    companies = configured_values(api_key.allowed_company)
    emails = configured_values(api_key.allowed_email)
    allowed_projects = parse_project_ids(getattr(api_key, "allowed_project_ids", None))
    if not (payload.guest_company or "").strip() and len(companies) == 1:
        payload.guest_company = companies[0]
    if not (payload.guest_email or "").strip() and len(emails) == 1:
        payload.guest_email = emails[0]
    if payload.project_id is None and allowed_projects is not None and len(allowed_projects) == 1:
        payload.project_id = allowed_projects[0]
    if has_project_filter(api_key) and not project_matches_key_scope(api_key, payload.project_id):
        raise HTTPException(status_code=403,
                            detail="API key is restricted to specific project scope")
    if has_ticket_filter(api_key) and not ticket_matches_key_scope(
        api_key, guest_company=payload.guest_company, guest_email=payload.guest_email,
        project_id=payload.project_id,
    ):
        raise HTTPException(status_code=403,
                            detail="API key is restricted to specific client/email scope")
    if payload.project_id is not None:
        project_exists = (await db.execute(
            select(Project.id).where(Project.id == payload.project_id, Project.workspace_id == workspace.id)
        )).scalar_one_or_none()
        if not project_exists:
            raise HTTPException(status_code=404, detail="Project not found")

    for attempt in range(3):
        ticket = Ticket(
            workspace_id=workspace.id,
            ticket_number=await _next_ticket_number(db),
            subject=payload.subject,
            description=payload.description,
            priority=payload.priority or "medium",
            category=payload.category or "general",
            status="open",
            is_guest=True,
            guest_name=payload.guest_name,
            guest_surname=payload.guest_surname,
            guest_email=payload.guest_email,
            guest_phone=payload.guest_phone,
            guest_company=payload.guest_company,
            guest_branch=payload.guest_branch,
            guest_office_number=payload.guest_office_number,
            related_project_id=payload.project_id,
            external_ref=payload.external_ref,
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        db.add(ticket)
        try:
            await db.flush()
            break
        except IntegrityError:  # someone took that number at the same moment
            await db.rollback()
            if attempt == 2:
                raise HTTPException(status_code=409, detail="Could not give the ticket a number; try again")
    # Marks it as made by a program, so its origin reads "system"
    db.add(TicketHistory(ticket_id=ticket.id, action="created", new_value="api"))
    await db.commit()
    await db.refresh(ticket)
    try:
        await dispatch_ticket_webhook(db, workspace.id, "ticket.created", ticket,
                                      source_api_key_id=api_key.id)
    except Exception:
        logger.warning("Partner webhook dispatch failed", exc_info=True)
    allow_internal = can_access_internal_comments(api_key)
    ctx = await _ticket_context(db, workspace, [ticket], frozenset(), False,
                                allow_internal=allow_internal)
    return JSONResponse(
        _ticket_to_dict(ticket, ctx, workspace_zone(workspace), workspace, frozenset()),
        status_code=201,
    )


async def _next_ticket_number(db: AsyncSession) -> str:
    """The next free ticket number. Numbers are unique across every company,
    so take the highest of the year anywhere, as the e-mail importer does
    (counting this company's tickets reused numbers and failed)."""
    prefix = f"TKT-{datetime.utcnow().year}-"
    numbers = (await db.execute(
        select(Ticket.ticket_number).where(Ticket.ticket_number.like(f"{prefix}%"))
    )).scalars().all()
    highest = max((int(n[len(prefix):]) for n in numbers if n[len(prefix):].isdecimal()), default=0)
    return f"{prefix}{highest + 1:05d}"


# ---------------------------------------------------------------------------
# PATCH /api/v1/tickets/{ticket_number}
# ---------------------------------------------------------------------------

@router.patch("/tickets/{ticket_number}")
async def update_ticket(
    ticket_number: str,
    payload: TicketUpdateRequest,
    auth=Depends(require_api_key),
    db: AsyncSession = Depends(get_session),
):
    """Update status, job card / closing fields and ticket details.

    Every changed field gets a history entry; reopening a done ticket clears
    its resolved/closed timestamps so polling integrations see an open ticket.
    """
    api_key, workspace = auth
    require_scope(api_key, "tickets:update")
    ticket = (
        await db.execute(
            select(Ticket).where(
                Ticket.workspace_id == workspace.id,
                Ticket.ticket_number == ticket_number,
            )
        )
    ).scalar_one_or_none()
    if not ticket or not ticket_matches_key_scope(
        api_key, guest_company=ticket.guest_company, guest_email=ticket.guest_email,
        project_id=ticket.related_project_id,
    ):
        raise HTTPException(status_code=404, detail="Ticket not found")

    now = datetime.utcnow()
    old_status = ticket.status

    def record(action, old, new):
        if old != new:
            db.add(TicketHistory(ticket_id=ticket.id, action=action, old_value=old,
                                 new_value=new, created_at=now))

    changed = False
    # A no-op status PATCH must not bump updated_at or notify partners.
    if payload.status is not None and payload.status != old_status:
        record("status_changed", old_status, payload.status)
        ticket.status = payload.status
        changed = True
        if payload.status == "resolved" and not ticket.resolved_at:
            ticket.resolved_at = now
        if payload.status == "closed":
            if not ticket.resolved_at:
                ticket.resolved_at = now
            if not ticket.closed_at:
                ticket.closed_at = now
        if (old_status in TICKET_DONE_STATUSES
                and payload.status not in TICKET_DONE_STATUSES):
            ticket.closed_at = None
            ticket.resolved_at = None
        if payload.status in TICKET_DONE_STATUSES:
            await stop_timer(db, TicketTimeEntry.ticket_id, ticket.id)

    for field, action in (
        ("priority", "priority_changed"), ("category", "category_changed"),
        ("subject", "subject_changed"), ("external_ref", "external_ref_changed"),
        ("close_type", "close_type_changed"),
        ("billable_traveling", "billable_traveling_changed"),
        ("billable_labour_onsite", "billable_labour_onsite_changed"),
        ("billable_remote_labour", "billable_remote_labour_changed"),
        ("billable_equipment_used", "billable_equipment_used_changed"),
    ):
        value = getattr(payload, field)
        if value is not None and getattr(ticket, field) != value:
            record(action, getattr(ticket, field), value)
            setattr(ticket, field, value)
            changed = True
    if payload.description is not None and ticket.description != payload.description:
        record("description_changed", None, "updated")   # don't copy 50k into history
        ticket.description = payload.description
        changed = True
    closing_notes = (payload.closing_notes if payload.closing_notes is not None
                     else payload.close_reason)
    if closing_notes is not None and ticket.closing_notes != closing_notes:
        record("closing_notes_changed", ticket.closing_notes, closing_notes)
        ticket.closing_notes = closing_notes
        changed = True

    if changed:
        ticket.updated_at = now
    await db.commit()
    await db.refresh(ticket)

    allow_internal = can_access_internal_comments(api_key)
    ctx = await _ticket_context(db, workspace, [ticket], frozenset(), False,
                                allow_internal=allow_internal)
    if changed:
        event = ("ticket.closed" if old_status != "closed" and ticket.status == "closed"
                 else "ticket.updated")
        try:
            await dispatch_ticket_webhook(db, workspace.id, event, ticket,
                                          source_api_key_id=api_key.id)
        except Exception:
            logger.warning("Partner webhook dispatch failed", exc_info=True)
    return JSONResponse(_ticket_to_dict(ticket, ctx, workspace_zone(workspace), workspace,
                                        frozenset()))


# ---------------------------------------------------------------------------
# POST /api/v1/tickets/{ticket_number}/comments
# ---------------------------------------------------------------------------

@router.post("/tickets/{ticket_number}/comments", status_code=201)
async def create_ticket_comment(
    ticket_number: str,
    payload: TicketCommentCreateRequest,
    auth=Depends(require_api_key),
    db: AsyncSession = Depends(get_session),
):
    """Post a partner reply onto one of this key's tickets.

    The comment is public unless the key was explicitly allowed to write
    internal notes. It never gets a staff user id: an optional author name is
    attributed in the comment text and in the response instead.
    """
    api_key, workspace = auth
    require_scope(api_key, "tickets:comment")
    ticket = (
        await db.execute(
            select(Ticket).where(
                Ticket.workspace_id == workspace.id,
                Ticket.ticket_number == ticket_number,
            )
        )
    ).scalar_one_or_none()
    if not ticket or not ticket_matches_key_scope(
        api_key, guest_company=ticket.guest_company, guest_email=ticket.guest_email,
        project_id=ticket.related_project_id,
    ):
        raise HTTPException(status_code=404, detail="Ticket not found")
    if payload.is_internal and not can_access_internal_comments(api_key):
        raise HTTPException(status_code=403,
                            detail="API key cannot write internal comments")

    now = datetime.utcnow()
    author = (payload.author_name or "").strip()[:200] or None
    content = f"[{author}] {payload.body}" if author else payload.body
    comment = TicketComment(
        ticket_id=ticket.id, user_id=None, content=content,
        is_internal=payload.is_internal, created_at=now,
    )
    db.add(comment)
    await db.flush()
    history_value = (f"{API_INTERNAL_NOTE_HISTORY_PREFIX}{api_key.name}"
                     if payload.is_internal else f"api:{api_key.name}")
    db.add(TicketHistory(ticket_id=ticket.id, action="commented",
                         new_value=history_value, created_at=now))
    # A private note must not move the public activity clock for another key.
    if not payload.is_internal:
        ticket.updated_at = now
    await db.commit()
    await db.refresh(comment)

    item = {
        "id": comment.id,
        "ticket_id": ticket.id,
        "ticket_number": ticket.ticket_number,
        "body": comment.content,
        "is_internal": comment.is_internal,
        "created_at": _utc(comment.created_at),
        "author_name": author,
        "author": ({"type": "partner", "id": None, "name": author} if author
                   else {"type": "customer", "id": None, "name": _customer_name(ticket)}),
    }
    try:
        await dispatch_ticket_webhook(db, workspace.id, "ticket.commented", ticket,
                                      comment=comment, source_api_key_id=api_key.id)
    except Exception:
        logger.warning("Partner webhook dispatch failed", exc_info=True)
    return JSONResponse(item, status_code=201)


# ---------------------------------------------------------------------------
# GET /api/v1/comments
# ---------------------------------------------------------------------------

@router.get("/comments")
async def list_comments(
    since: Optional[str] = Query(None, description="Only comments written since this time"),
    ticket_number: Optional[str] = Query(None, description="Only this ticket's comments"),
    include_internal: Optional[bool] = Query(
        None,
        description="Include private notes "
                    "(defaults to the key's allow_internal_comments setting)",
    ),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    auth=Depends(require_api_key),
    db: AsyncSession = Depends(get_session),
):
    """Comments on your workspace's tickets, oldest first, a page at a time.
    Comments are never edited, so a sync can ask only for those since the
    newest it already has."""
    api_key, workspace = auth
    require_scope(api_key, "tickets:read")
    include_internal = resolve_include_internal(api_key, include_internal)
    conditions = [Ticket.workspace_id == workspace.id]
    key_scope = ticket_scope_sql_filter(api_key)
    if key_scope is not None:
        conditions.append(key_scope)
    written = _since(since, "since")
    if written:
        conditions.append(TicketComment.created_at >= written)
    if ticket_number:
        conditions.append(Ticket.ticket_number == ticket_number)
    if not include_internal:
        conditions.append(TicketComment.is_internal == False)
    where = and_(*conditions)
    total = await db.scalar(
        select(func.count()).select_from(TicketComment)
        .join(Ticket, Ticket.id == TicketComment.ticket_id).where(where)) or 0
    rows = (await db.execute(
        select(TicketComment, Ticket).join(Ticket, Ticket.id == TicketComment.ticket_id)
        .where(where).order_by(TicketComment.created_at.asc(), TicketComment.id.asc())
        .offset(offset).limit(limit)
    )).all()
    users = await _users(db, workspace.id, {c.user_id for c, _ in rows})
    return JSONResponse({**_page(rows, total, limit, offset), "comments": [
        {**_comment_item(c, users, _customer_name(t)), "ticket_id": t.id, "ticket_number": t.ticket_number}
        for c, t in rows]})


# ---------------------------------------------------------------------------
# GET /api/v1/users
# ---------------------------------------------------------------------------

@router.get("/users")
async def list_users(
    auth=Depends(require_api_key),
    db: AsyncSession = Depends(get_session),
):
    """Everyone in your workspace, including deactivated accounts."""
    api_key, workspace = auth
    require_scope(api_key, "users:read")
    users = (await db.execute(
        select(User).where(User.workspace_id == workspace.id).order_by(User.id)
    )).scalars().all()
    return JSONResponse({"count": len(users), "users": [{
        "id": u.id, "name": u.shown_name or u.username, "username": u.username,
        "email": u.email, "is_active": u.is_active, "role": "admin" if u.is_admin else "member",
        "sees_all_tickets": bool(u.is_admin or u.can_see_all_tickets),
    } for u in users]})


# ---------------------------------------------------------------------------
# GET /api/v1/tasks
# ---------------------------------------------------------------------------

@router.get("/tasks")
async def list_tasks(
    status: Optional[str] = Query(None, description="todo, in_progress, blocked, done; several separated by commas"),
    project_id: Optional[list[str]] = Query(None, description="Filter by one or more project IDs"),
    project_ids: Optional[list[str]] = Query(None, description="Filter by comma-separated or repeated project IDs"),
    assignee_id: Optional[str] = Query(None, description="A user id, or 'none' for nobody"),
    updated_since: Optional[str] = Query(None),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    auth=Depends(require_api_key),
    db: AsyncSession = Depends(get_session),
):
    """Tasks in your workspace's projects."""
    api_key, workspace = auth
    require_scope(api_key, "tasks:read")
    conditions = [Project.workspace_id == workspace.id]
    if status:
        conditions.append(Task.status.in_([s.strip() for s in status.split(",") if s.strip()]))
    effective_projects = _effective_project_ids(api_key, _parse_project_ids(project_id, project_ids))
    if effective_projects is not None:
        conditions.append(Task.project_id.in_(effective_projects))
    if assignee_id:
        if assignee_id.strip().lower() == "none":
            conditions.append(~exists().where(Assignment.task_id == Task.id))
        elif assignee_id.strip().isdecimal():
            conditions.append(exists().where(Assignment.task_id == Task.id,
                                             Assignment.assignee_id == int(assignee_id)))
        else:
            raise HTTPException(status_code=400, detail="assignee_id: a user id, or 'none'")
    changed = _since(updated_since, "updated_since")
    if changed:
        conditions.append(or_(Task.updated_at >= changed, Task.created_at >= changed,
                              Task.completed_at >= changed, Task.archived_at >= changed))
    where = and_(*conditions)
    total = await db.scalar(
        select(func.count()).select_from(Task).join(Project, Project.id == Task.project_id).where(where)) or 0
    rows = (await db.execute(
        select(Task, Project.name).join(Project, Project.id == Task.project_id)
        .where(where).order_by(Task.id.asc()).offset(offset).limit(limit)
    )).all()
    ids = [task.id for task, _ in rows]
    holders, worked, entries = {}, {}, {}
    if ids:
        for task_id, user_id in (await db.execute(
            select(Assignment.task_id, Assignment.assignee_id).where(Assignment.task_id.in_(ids))
        )).all():
            holders.setdefault(task_id, []).append(user_id)
        for e in (await db.execute(
            select(TaskTimeEntry).where(TaskTimeEntry.task_id.in_(ids))
        )).scalars().all():
            entries.setdefault(e.task_id, []).append(e)
        now = datetime.utcnow()
        worked = {task_id: worked_seconds(es, now) for task_id, es in entries.items()}
    users = await _users(db, workspace.id, {u for us in holders.values() for u in us})
    today = local_today(workspace_zone(workspace))
    tasks = []
    for task, project_name in rows:
        status_value = getattr(task.status, "value", task.status)
        done = task.status == TaskStatus.done
        tasks.append({
            "id": task.id, "title": task.title,
            "project": {"id": task.project_id, "name": project_name},
            "parent_task_id": task.parent_task_id,
            "assignees": [_person(users, u) for u in dict.fromkeys(holders.get(task.id, []))],
            "status": status_value,
            "priority": getattr(task.priority, "value", task.priority),
            "is_blocked": task.status == TaskStatus.blocked,
            "start_date": _utc(task.start_date),
            "due_date": _utc(task.due_date),
            "is_overdue": bool(task.due_date and task.due_date < today and not done and not task.is_archived),
            "created_at": _utc(task.created_at),
            "updated_at": _utc(task.updated_at),
            # Finishing and archiving are separate events now; older rows still
            # carry the finish time in archived_at.
            "completed_at": _utc(task.completed_at or task.archived_at) if done else None,
            "is_archived": task.is_archived,
            "coverage": task.close_type,
            "time_worked_seconds": worked.get(task.id, 0),
        })
    return JSONResponse({**_page(rows, total, limit, offset), "tasks": tasks})


# ---------------------------------------------------------------------------
# POST /api/v1/tasks/archive-done
# ---------------------------------------------------------------------------

@router.post("/tasks/archive-done")
async def archive_done_tasks(
    project_id: Optional[list[str]] = Query(None),
    project_ids: Optional[list[str]] = Query(None),
    older_than_days: Optional[int] = Query(None, ge=0),
    payload: Optional[ArchiveDoneRequest] = None,
    auth=Depends(require_api_key),
    db: AsyncSession = Depends(get_session),
):
    """Archive this workspace's finished, still-unarchived tasks in one call.

    Filters may be sent as query parameters or as a JSON body. A bot that runs
    this every night only ever sees work belonging to its own API key.
    """
    api_key, workspace = auth
    require_scope(api_key, "tasks:write")
    body = payload or ArchiveDoneRequest()
    body_ids: list[int] = []
    if body.project_id is not None:
        if body.project_id <= 0:
            raise HTTPException(status_code=400, detail="project_id: must be positive")
        body_ids.append(body.project_id)
    for pid in body.project_ids or ():
        if pid <= 0:
            raise HTTPException(status_code=400, detail="project_ids: must be positive")
        if pid not in body_ids:
            body_ids.append(pid)
    requested_projects = tuple(body_ids) if body_ids else _parse_project_ids(project_id, project_ids)
    effective_projects = _effective_project_ids(api_key, requested_projects)
    older_than_days = body.older_than_days if body.older_than_days is not None else older_than_days

    conditions = [Project.workspace_id == workspace.id,
                  Task.status == TaskStatus.done, Task.is_archived == False]  # noqa: E712
    if effective_projects is not None:
        # The workspace join above stays in force, so a project id from another
        # company simply matches no rows instead of widening the caller's scope.
        conditions.append(Task.project_id.in_(effective_projects))
    if older_than_days is not None:
        finished_at = func.coalesce(Task.completed_at, Task.archived_at)
        conditions.append(finished_at < datetime.utcnow() - timedelta(days=older_than_days))

    rows = (await db.execute(
        select(Task).join(Project, Project.id == Task.project_id)
        .where(and_(*conditions)).order_by(Task.id.asc())
    )).scalars().all()
    now = datetime.utcnow()
    ids = []
    for task in rows:
        task.is_archived = True
        task.archived_at = now
        task.updated_at = now
        if task.status == TaskStatus.done and task.completed_at is None:
            task.completed_at = now
        ids.append(task.id)
    if ids:
        await db.commit()
    return JSONResponse({"archived_count": len(ids), "task_ids": ids})


# ---------------------------------------------------------------------------
# POST /api/v1/tasks/{task_id}/archive
# ---------------------------------------------------------------------------

@router.post("/tasks/{task_id}/archive")
async def archive_task(
    task_id: int,
    auth=Depends(require_api_key),
    db: AsyncSession = Depends(get_session),
):
    """Explicitly archive one task. Repeat calls are harmless."""
    api_key, workspace = auth
    require_scope(api_key, "tasks:write")
    task = (await db.execute(
        select(Task).join(Project, Project.id == Task.project_id).where(
            Task.id == task_id, Project.workspace_id == workspace.id)
    )).scalar_one_or_none()
    if not task or not project_matches_key_scope(api_key, task.project_id):
        raise HTTPException(status_code=404, detail="Task not found")

    if not task.is_archived:
        now = datetime.utcnow()
        task.is_archived = True
        task.archived_at = now
        task.updated_at = now
        if task.status == TaskStatus.done and task.completed_at is None:
            task.completed_at = now
        await db.commit()

    return JSONResponse({
        "id": task.id,
        "status": getattr(task.status, "value", task.status),
        "is_archived": task.is_archived,
        "archived_at": _utc(task.archived_at),
        "completed_at": _utc(task.completed_at) if task.status == TaskStatus.done else None,
    })


# ---------------------------------------------------------------------------
# GET /api/v1/projects
# ---------------------------------------------------------------------------

@router.get("/projects")
async def list_projects(
    include_archived: bool = Query(False),
    project_id: Optional[list[str]] = Query(None, description="Filter by one or more project IDs"),
    project_ids: Optional[list[str]] = Query(None, description="Filter by comma-separated or repeated project IDs"),
    auth=Depends(require_api_key),
    db: AsyncSession = Depends(get_session),
):
    """Projects with their progress, counted the way the Team Overview counts."""
    api_key, workspace = auth
    require_scope(api_key, "projects:read")
    query = select(Project).where(Project.workspace_id == workspace.id)
    if not include_archived:
        query = query.where(Project.is_archived == False)
    effective_projects = _effective_project_ids(api_key, _parse_project_ids(project_id, project_ids))
    if effective_projects is not None:
        query = query.where(Project.id.in_(effective_projects))
    projects = (await db.execute(query.order_by(Project.id))).scalars().all()
    ids = [p.id for p in projects]
    today = local_today(workspace_zone(workspace))
    counts = await project_counts(db, ids, today)
    per_task, manual = {}, {}
    if ids:
        for project_id, task_id, started_at, ended_at in (await db.execute(
            select(Task.project_id, TaskTimeEntry.task_id, TaskTimeEntry.started_at, TaskTimeEntry.ended_at)
            .join(Task, Task.id == TaskTimeEntry.task_id).where(Task.project_id.in_(ids))
        )).all():
            per_task.setdefault((project_id, task_id), []).append(
                SimpleNamespace(started_at=started_at, ended_at=ended_at))
        manual = dict((await db.execute(
            select(Task.project_id, func.sum(TimeLog.hours)).join(Task, Task.id == TimeLog.task_id)
            .where(Task.project_id.in_(ids)).group_by(Task.project_id)
        )).all())
    now = datetime.utcnow()
    worked = {}
    for (project_id, _), entries in per_task.items():
        worked[project_id] = worked.get(project_id, 0) + worked_seconds(entries, now)
    return JSONResponse({"count": len(projects), "projects": [{
        "id": p.id, "name": p.name, "is_archived": p.is_archived,
        "start_date": _utc(p.start_date), "due_date": _utc(p.due_date),
        "tasks": counts[p.id]["total"], "tasks_done": counts[p.id]["done"],
        "tasks_open": counts[p.id]["total"] - counts[p.id]["done"],
        "tasks_overdue": counts[p.id]["overdue"], "tasks_blocked": counts[p.id]["blocked"],
        "percent_done": counts[p.id]["percent"],
        "time_worked_seconds": worked.get(p.id, 0),
        "time_logged_hours": round(float(manual.get(p.id) or 0), 2),
    } for p in projects]})


# ---------------------------------------------------------------------------
# GET /api/v1/time-entries
# ---------------------------------------------------------------------------

@router.get("/time-entries")
async def list_time_entries(
    since: Optional[str] = Query(None, description="Default: 30 days ago"),
    until: Optional[str] = Query(None, description="Default: now"),
    user_id: Optional[int] = Query(None),
    project_id: Optional[list[str]] = Query(None, description="Filter by one or more project IDs"),
    project_ids: Optional[list[str]] = Query(None, description="Filter by comma-separated or repeated project IDs"),
    limit: int = Query(500, ge=1, le=2000),
    offset: int = Query(0, ge=0),
    auth=Depends(require_api_key),
    db: AsyncSession = Depends(get_session),
):
    """Timer entries on tickets and tasks, and hours typed in by hand, that
    overlap the period. Running timers count up to now."""
    api_key, workspace = auth
    require_scope(api_key, "time:read")
    effective_projects = _effective_project_ids(api_key, _parse_project_ids(project_id, project_ids))
    now = datetime.utcnow()
    start = _since(since, "since") or now - timedelta(days=30)
    end = _since(until, "until") or now
    rows = []

    def overlaps(model):
        cond = [model.started_at < end, or_(model.ended_at.is_(None), model.ended_at >= start)]
        if user_id is not None:
            cond.append(model.user_id == user_id)
        return cond

    # A client key must not learn ticket numbers (or staff task titles) from
    # time entries belonging to somebody else.
    ticket_entries = select(TicketTimeEntry, Ticket.ticket_number).join(
        Ticket, Ticket.id == TicketTimeEntry.ticket_id).where(
        Ticket.workspace_id == workspace.id, *overlaps(TicketTimeEntry))
    key_scope = ticket_scope_sql_filter(api_key)
    if key_scope is not None:
        ticket_entries = ticket_entries.where(key_scope)
    if effective_projects is not None:
        ticket_entries = ticket_entries.where(Ticket.related_project_id.in_(effective_projects))
    for e, number in (await db.execute(ticket_entries)).all():
        rows.append(("ticket", e, {"id": e.ticket_id, "ticket_number": number}, None))

    if not has_ticket_filter(api_key):
        task_cond = [Project.workspace_id == workspace.id, *overlaps(TaskTimeEntry)]
        if effective_projects is not None:
            task_cond.append(Task.project_id.in_(effective_projects))
        for e, title, pid in (await db.execute(
            select(TaskTimeEntry, Task.title, Task.project_id).join(Task, Task.id == TaskTimeEntry.task_id)
            .join(Project, Project.id == Task.project_id)
            .where(*task_cond)
        )).all():
            rows.append(("task", e, None, {"id": e.task_id, "title": title, "project_id": pid}))
        manual_cond = [Project.workspace_id == workspace.id,
                       TimeLog.logged_at >= start, TimeLog.logged_at < end]
        if user_id is not None:
            manual_cond.append(TimeLog.user_id == user_id)
        if effective_projects is not None:
            manual_cond.append(Task.project_id.in_(effective_projects))
        for log, title, pid in (await db.execute(
            select(TimeLog, Task.title, Task.project_id).join(Task, Task.id == TimeLog.task_id)
            .join(Project, Project.id == Task.project_id).where(*manual_cond)
        )).all():
            rows.append(("manual", log, None,
                         {"id": log.task_id, "title": title, "project_id": pid}))

    users = await _users(db, workspace.id, {r[1].user_id for r in rows})
    out = []
    for kind, e, ticket, task in rows:
        if kind == "manual":
            item = {"id": f"manual-{e.id}", "kind": kind, "started_at": _utc(e.logged_at),
                    "ended_at": None, "running": False, "seconds": int(e.hours * 3600)}
            moment = e.logged_at
        else:
            item = {"id": f"{kind}-{e.id}", "kind": kind, "started_at": _utc(e.started_at),
                    "ended_at": _utc(e.ended_at), "running": e.ended_at is None,
                    "seconds": int(((e.ended_at or now) - e.started_at).total_seconds())}
            moment = e.started_at
        item.update({"user": _person(users, e.user_id), "ticket": ticket, "task": task})
        out.append((moment, item))
    out.sort(key=lambda pair: (pair[0], pair[1]["id"]))
    page = [item for _, item in out[offset:offset + limit]]
    return JSONResponse({**_page(page, len(out), limit, offset),
                         "since": _utc(start), "until": _utc(end), "entries": page})


# ---------------------------------------------------------------------------
# GET /api/v1/overview
# ---------------------------------------------------------------------------

@router.get("/overview")
async def overview(
    auth=Depends(require_api_key),
    db: AsyncSession = Depends(get_session),
):
    """The numbers behind the helpdesk's Team Overview page, worked out by the
    same code, so a dashboard and the page always agree."""
    api_key, workspace = auth
    require_scope(api_key, "overview:read")
    data = await build_overview(db, workspace)
    allowed_projects = parse_project_ids(getattr(api_key, "allowed_project_ids", None))
    overview_projects = (
        [p for p in data["projects"] if p.get("id") in allowed_projects]
        if allowed_projects is not None else data["projects"]
    )
    return JSONResponse(_jsonable({
        "generated_at": datetime.utcnow(),
        "open_tickets": data["open_tickets"],
        "waiting_for_first_reply": data["tickets"]["no_reply"],
        "tickets_unassigned": data["tickets"]["unassigned"],
        "tickets_past_end_date": data["tickets"]["overdue"],
        "tickets_quiet": data["tickets"]["quiet"],
        "tasks_overdue": data["tasks"]["overdue"],
        "tasks_blocked": data["tasks"]["blocked"],
        "tasks_unassigned": data["tasks"]["unassigned"],
        "needs_someone": data["needs_someone"],
        "people_on_a_timer": data["timers_running"],
        "average_first_reply_business_hours_30d": data["first_reply_hours"],
        "last_24_hours": data["last_day"],
        "last_7_days": data["last_week"],
        "still_assigned_to_deactivated": data["left_behind"],
        "team": data["team"],
        "projects": overview_projects,
    }))


# ---------------------------------------------------------------------------
# GET /api/v1/me — safe metadata about the calling key (no scope needed)
# ---------------------------------------------------------------------------

@router.get("/me")
async def api_key_identity(auth=Depends(require_api_key)):
    """Tell an integration which key and client it is acting as.

    Never returns the key hash or webhook secret.
    """
    api_key, workspace = auth
    scopes = parse_scopes(api_key.scopes)
    allowed_projects = parse_project_ids(getattr(api_key, "allowed_project_ids", None))
    return JSONResponse({
        "key_name": api_key.name,
        "key_prefix": api_key.key_prefix,
        "workspace": {"id": workspace.id, "name": workspace.name},
        "scopes": sorted(scopes) if scopes is not None else ["*"],
        "allowed_company": api_key.allowed_company,
        "allowed_email": api_key.allowed_email,
        "allowed_email_domain": api_key.allowed_email_domain,
        "allowed_project_ids": list(allowed_projects) if allowed_projects is not None else None,
        "allow_internal_comments": bool(api_key.allow_internal_comments),
        "can_access_internal_comments": can_access_internal_comments(api_key),
        "webhook_configured": bool(api_key.webhook_url),
        "webhook_events": api_key.webhook_events,
    })


# ---------------------------------------------------------------------------
# GET /api/v1/ping  — connectivity test (no auth needed)
# ---------------------------------------------------------------------------

@router.get("/ping")
async def ping():
    """Quick connectivity check. No API key required."""
    return JSONResponse({"status": "ok", "message": "CEM API is reachable"})
