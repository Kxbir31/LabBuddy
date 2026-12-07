"""Authentication routes: register, login, logout, and current user."""

from fastapi import APIRouter, Depends, Request, status

from api.schemas.auth import AuthTokenData, LoginRequest, RegisterRequest, UserPublic
from api.schemas.common import ApiResponse
from app.dependencies import (
    get_auth_rate_limiter,
    get_auth_service,
    get_current_token,
    get_current_user,
)
from database.models import StoredUser
from services.application.auth_service import AuthRateLimiter, AuthService

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


def _to_public_user(user: StoredUser) -> UserPublic:
    return UserPublic(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        is_active=user.is_active,
        created_at=user.created_at,
    )


@router.post(
    "/register",
    response_model=ApiResponse[AuthTokenData],
    status_code=status.HTTP_201_CREATED,
)
def register(
    request: Request,
    payload: RegisterRequest,
    auth_service: AuthService = Depends(get_auth_service),
    rate_limiter: AuthRateLimiter = Depends(get_auth_rate_limiter),
) -> ApiResponse[AuthTokenData]:
    """Register a new user and return a bearer session token."""
    client_ip = request.client.host if request.client else "unknown"
    rate_limiter.check_and_record(f"register:{client_ip}")
    user, token, expires_at = auth_service.register(
        email=payload.email,
        password=payload.password,
        full_name=payload.full_name,
    )
    return ApiResponse[AuthTokenData](
        success=True,
        data=AuthTokenData(
            access_token=token,
            expires_at=expires_at,
            user=_to_public_user(user),
        ),
        message="Account registered successfully.",
    )


@router.post("/login", response_model=ApiResponse[AuthTokenData])
def login(
    request: Request,
    payload: LoginRequest,
    auth_service: AuthService = Depends(get_auth_service),
    rate_limiter: AuthRateLimiter = Depends(get_auth_rate_limiter),
) -> ApiResponse[AuthTokenData]:
    """Authenticate credentials and return a bearer session token."""
    client_ip = request.client.host if request.client else "unknown"
    rate_limiter.check_and_record(f"login:{client_ip}")
    user, token, expires_at = auth_service.login(
        email=payload.email,
        password=payload.password,
    )
    return ApiResponse[AuthTokenData](
        success=True,
        data=AuthTokenData(
            access_token=token,
            expires_at=expires_at,
            user=_to_public_user(user),
        ),
        message="Signed in successfully.",
    )


@router.post("/logout", response_model=ApiResponse[dict[str, bool]])
def logout(
    token: str = Depends(get_current_token),
    auth_service: AuthService = Depends(get_auth_service),
) -> ApiResponse[dict[str, bool]]:
    """Revoke the caller's active bearer session token."""
    auth_service.logout(token)
    return ApiResponse[dict[str, bool]](
        success=True,
        data={"logged_out": True},
        message="Signed out successfully.",
    )


@router.get("/me", response_model=ApiResponse[UserPublic])
def me(current_user: StoredUser = Depends(get_current_user)) -> ApiResponse[UserPublic]:
    """Return the authenticated user's profile."""
    return ApiResponse[UserPublic](
        success=True,
        data=_to_public_user(current_user),
        message=None,
    )
