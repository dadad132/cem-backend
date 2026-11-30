import re
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.core.security import create_access_token, create_refresh_token, verify_password, get_password_hash
from app.models.user import User, UserCreate, UserRead
from app.models.workspace import Workspace

router = APIRouter(prefix="/auth", tags=["auth"])


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class LoginRequest(BaseModel):
    email: Optional[str] = None
    username: Optional[str] = None
    password: str


@router.post("/login", response_model=TokenResponse)
async def login(data: LoginRequest, db: AsyncSession = Depends(get_db)):
    username = (data.username or "").strip()
    email = (data.email or "").strip()
    identifier = username or email
    if not identifier:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Incorrect email or password")

    # Match unique username first; fall back to email only when unambiguous
    user = (await db.execute(select(User).where(User.username == identifier))).scalar_one_or_none()
    user_id = None
    if not user:
        # Only need to know whether the email is ambiguous, not load user rows.
        matches = (await db.execute(
            select(User.id).where(User.email == identifier).limit(2)
        )).scalars().all()
        if len(matches) > 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Multiple accounts share this email. Please log in with your username.",
            )
        user_id = matches[0] if matches else None

    if user_id is not None:
        user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()

    if not user or not verify_password(data.password, user.hashed_password):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Incorrect email or password")

    return TokenResponse(
        access_token=create_access_token(user.id),
        refresh_token=create_refresh_token(user.id),
    )


@router.post("/signup", response_model=UserRead, status_code=201)
async def signup(data: UserCreate, db: AsyncSession = Depends(get_db)):
    if not data.email:
        raise HTTPException(status_code=400, detail="Email is required")

    exists = await db.execute(select(User.id).where(User.email == data.email).limit(1))
    if exists.first():
        raise HTTPException(status_code=400, detail="Email already registered")

    base_username = (data.username or data.email.split("@", 1)[0]).strip().lower()
    base_username = re.sub(r"[^a-z0-9_.-]+", "_", base_username).strip("._-") or "user"

    username = base_username
    while True:
        existing_user = await db.execute(select(User).where(User.username == username))
        if not existing_user.scalar_one_or_none():
            break
        username = f"{base_username}_{uuid.uuid4().hex[:6]}"

    ws = Workspace(name=f"{data.full_name or data.email}'s Workspace")
    db.add(ws)
    await db.flush()

    user = User(
        username=username,
        email=data.email,
        full_name=data.full_name or "",
        hashed_password=get_password_hash(data.password),
        workspace_id=ws.id,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return UserRead(
        id=user.id,
        username=user.username,
        email=user.email,
        full_name=user.full_name,
        is_active=user.is_active,
        is_admin=user.is_admin,
    )
