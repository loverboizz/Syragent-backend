"""
Authentication Endpoints.

Handles:
  - POST /api/v1/auth/register: Register Company + Super Admin
  - POST /api/v1/auth/login: Authenticate user & issue JWT
  - GET  /api/v1/auth/me: Retrieve current authenticated user profile & permissions
  - GET  /api/v1/auth/syragent-token: Issue HS256 identity_token for Syragent Chat Widget (Level 2)
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.chat import SlidingWindowRateLimiter, _get_client_ip
from app.core.config import settings
from app.core.database import get_db
from app.core.deps import get_current_active_user
from app.core.permissions import ServiceScopeMode
from app.core.security import create_access_token, hash_password, verify_password
from app.models.company import Company
from app.models.user import User, UserRole
from app.services.identity_service import sign_enterprise_identity_token
from app.schemas.user import (
    TokenResponse,
    UserLoginRequest,
    UserRegisterRequest,
    UserResponse,
)

router = APIRouter(prefix="/auth", tags=["Authentication"])

_login_rate_limiter = SlidingWindowRateLimiter(max_requests=15, window_seconds=60)
_register_rate_limiter = SlidingWindowRateLimiter(max_requests=5, window_seconds=60)
# Dummy bcrypt hash used to equalize response time when login email does not exist (anti-enumeration)
_DUMMY_BCRYPT_HASH = hash_password("syragent-dummy-timing-guard-password")


@router.post(
    "/register",
    response_model=TokenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register new Company & Super Admin",
)
async def register(
    payload: UserRegisterRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Bootstrap a new Company with its initial Super Admin account:
      - Rate-limited per IP
      - Normalizes email to lowercase
      - Ensures company name & email are unique
      - Hashes password using bcrypt
      - Creates Company and User atomically
      - Returns JWT access token + UserResponse
    """
    allowed, retry_after = _register_rate_limiter.is_allowed(_get_client_ip(request))
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Quá nhiều yêu cầu đăng ký. Vui lòng thử lại sau {retry_after} giây.",
            headers={"Retry-After": str(retry_after)},
        )

    normalized_email = str(payload.email).strip().lower()
    normalized_company = payload.company_name.strip()

    # 1. Check if email already registered (case-insensitive)
    email_check = await db.execute(
        select(User).where(func.lower(User.email) == normalized_email)
    )
    if email_check.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="An account with this email already exists.",
        )

    # 2. Check if company name already registered
    company_check = await db.execute(
        select(Company).where(Company.name == normalized_company)
    )
    if company_check.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A company with this name already exists.",
        )

    # 3. Create Company
    company = Company(name=normalized_company)
    db.add(company)
    await db.flush()  # Generates company.id

    # 4. Create Super Admin User
    user = User(
        company_id=company.id,
        full_name=(payload.full_name or "").strip() or None,
        email=normalized_email,
        hashed_password=hash_password(payload.password),
        role=UserRole.SUPER_ADMIN,
        is_active=True,
        service_scope_mode=ServiceScopeMode.ALL.value,
        token_version=1,
    )
    db.add(user)
    await db.flush()
    await db.refresh(user)

    # 5. Issue JWT Token
    access_token = create_access_token(
        subject=user.id,
        token_version=user.token_version,
    )
    return TokenResponse(
        access_token=access_token,
        user=UserResponse.from_user(user),
    )


@router.post(
    "/login",
    response_model=TokenResponse,
    summary="Login and obtain JWT token",
)
async def login(
    payload: UserLoginRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Authenticate user credentials:
      - Rate-limited per IP
      - Case-insensitive email lookup + timing-equalized bcrypt verification
      - Checks if user account is active
      - Issues new JWT access token + UserResponse with effective permissions
    """
    allowed, retry_after = _login_rate_limiter.is_allowed(_get_client_ip(request))
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Quá nhiều lần đăng nhập thất bại. Vui lòng thử lại sau {retry_after} giây.",
            headers={"Retry-After": str(retry_after)},
        )

    normalized_email = str(payload.email).strip().lower()
    result = await db.execute(
        select(User)
        .options(
            selectinload(User.user_permissions),
            selectinload(User.service_scopes),
        )
        .where(func.lower(User.email) == normalized_email)
    )
    user = result.scalar_one_or_none()

    if not user:
        verify_password(payload.password, _DUMMY_BCRYPT_HASH)
        password_ok = False
    else:
        password_ok = verify_password(payload.password, user.hashed_password)

    if not user or not password_ok:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account has been deactivated. Please contact your administrator.",
        )

    access_token = create_access_token(
        subject=user.id,
        token_version=user.token_version,
    )
    return TokenResponse(
        access_token=access_token,
        user=UserResponse.from_user(user),
    )


@router.get(
    "/me",
    response_model=UserResponse,
    summary="Get current user profile and effective permissions",
)
async def get_me(
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    """Return the profile, permissions, and service scope for the authenticated user."""
    return UserResponse.from_user(current_user)


@router.get(
    "/syragent-token",
    summary="Issue signed HS256 identity_token for Syragent Chat Widget (Level 2)",
)
async def get_syragent_identity_token(
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    """
    Sign a short-lived (30m) HS256 JWT for the currently authenticated user using
    `SYRAGENT_IDENTITY_SECRET` from backend environment variables.
    `sub` is strictly derived from the server-side authenticated user session.
    """
    secret = (settings.SYRAGENT_IDENTITY_SECRET or "").strip()
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SYRAGENT_IDENTITY_SECRET chưa được cấu hình ở biến môi trường backend.",
        )

    expires_in = 1800
    role_val = current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role)
    token = sign_enterprise_identity_token(
        secret=secret,
        user_id=str(current_user.id),
        email=current_user.email,
        name=current_user.full_name or current_user.email,
        role=role_val,
        metadata={"company_id": str(current_user.company_id)},
        expires_in_seconds=expires_in,
    )
    return {
        "identity_token": token,
        "expires_in": expires_in,
    }
