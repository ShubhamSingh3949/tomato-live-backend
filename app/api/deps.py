from dataclasses import dataclass

from fastapi import Depends, Header
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.exceptions import ForbiddenError, UnauthorizedError
from app.core.security import decode_access_token
from app.models.entities import Restaurant, Rider, User, UserRole


@dataclass
class AuthContext:
    user_id: str
    role: str
    email: str
    restaurant_id: str | None = None
    rider_id: str | None = None


def get_current_user(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> AuthContext:
    if not authorization:
        raise UnauthorizedError("Missing Authorization header")
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise UnauthorizedError("Invalid Authorization header; expected Bearer <token>")
    token = parts[1].strip()
    try:
        payload = decode_access_token(token)
    except Exception:
        raise UnauthorizedError("Invalid or expired authentication token")

    user_id = payload.get("sub")
    if not user_id:
        raise UnauthorizedError("Token missing subject")

    user = db.get(User, user_id)
    if user is None or not user.is_active:
        raise UnauthorizedError("User account not found or inactive")

    restaurant_id = payload.get("restaurant_id")
    rider_id = payload.get("rider_id")

    if user.role == UserRole.RESTAURANT.value and not restaurant_id:
        rest = db.execute(select(Restaurant.id).where(Restaurant.owner_user_id == user.id)).scalar_one_or_none()
        restaurant_id = rest
    if user.role == UserRole.RIDER.value and not rider_id:
        rid = db.execute(select(Rider.id).where(Rider.user_id == user.id)).scalar_one_or_none()
        rider_id = rid

    return AuthContext(
        user_id=user.id,
        role=user.role,
        email=user.email,
        restaurant_id=restaurant_id,
        rider_id=rider_id,
    )


def require_roles(*allowed_roles: str):
    def _dep(ctx: AuthContext = Depends(get_current_user)) -> AuthContext:
        if ctx.role not in allowed_roles:
            raise ForbiddenError(f"Role '{ctx.role}' is not permitted to perform this action")
        return ctx

    return _dep
