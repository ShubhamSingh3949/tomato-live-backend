from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import AuthContext, get_current_user
from app.core.database import get_db
from app.core.exceptions import ConflictError, UnauthorizedError
from app.core.security import create_access_token, hash_password, verify_password
from app.models.entities import Restaurant, Rider, User, UserRole
from app.schemas.api import LoginRequest, RegisterRequest, TokenResponse, UserOut

router = APIRouter(prefix="/api/auth", tags=["Authentication"])


@router.post("/register", response_model=TokenResponse, status_code=201)
def register(payload: RegisterRequest, db: Session = Depends(get_db)):
    existing = db.execute(select(User).where(User.email == payload.email.lower())).scalar_one_or_none()
    if existing:
        raise ConflictError("An account with this email already exists", code="EMAIL_EXISTS")

    user = User(
        email=payload.email.lower(),
        name=payload.name,
        password_hash=hash_password(payload.password),
        role=payload.role,
    )
    db.add(user)
    db.flush()

    restaurant_id = None
    rider_id = None

    if payload.role == UserRole.RESTAURANT.value:
        rest = Restaurant(
            owner_user_id=user.id,
            name=payload.restaurant_name or f"{payload.name}'s Kitchen",
            lat=payload.lat if payload.lat is not None else 30.9010,
            lng=payload.lng if payload.lng is not None else 75.8573,
        )
        db.add(rest)
        db.flush()
        restaurant_id = rest.id
    elif payload.role == UserRole.RIDER.value:
        rider = Rider(
            user_id=user.id,
            name=payload.name,
            capacity=payload.capacity,
            is_available=True,
            last_lat=payload.lat,
            last_lng=payload.lng,
        )
        db.add(rider)
        db.flush()
        rider_id = rider.id

    db.commit()

    extra = {}
    if restaurant_id:
        extra["restaurant_id"] = restaurant_id
    if rider_id:
        extra["rider_id"] = rider_id
    token = create_access_token(user.id, user.role, extra_claims=extra)

    return TokenResponse(
        access_token=token,
        user_id=user.id,
        role=user.role,
        restaurant_id=restaurant_id,
        rider_id=rider_id,
    )


@router.post("/login", response_model=TokenResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)):
    user = db.execute(select(User).where(User.email == payload.email.lower())).scalar_one_or_none()
    if user is None or not verify_password(payload.password, user.password_hash):
        raise UnauthorizedError("Invalid email or password")

    restaurant_id = None
    rider_id = None
    extra = {}

    if user.role == UserRole.RESTAURANT.value:
        rest = db.execute(select(Restaurant.id).where(Restaurant.owner_user_id == user.id)).scalar_one_or_none()
        if rest:
            restaurant_id = rest
            extra["restaurant_id"] = rest
    elif user.role == UserRole.RIDER.value:
        rid = db.execute(select(Rider.id).where(Rider.user_id == user.id)).scalar_one_or_none()
        if rid:
            rider_id = rid
            extra["rider_id"] = rid

    token = create_access_token(user.id, user.role, extra_claims=extra)
    return TokenResponse(
        access_token=token,
        user_id=user.id,
        role=user.role,
        restaurant_id=restaurant_id,
        rider_id=rider_id,
    )


@router.get("/me", response_model=UserOut)
def me(ctx: AuthContext = Depends(get_current_user), db: Session = Depends(get_db)):
    user = db.get(User, ctx.user_id)
    return UserOut(
        id=user.id,
        email=user.email,
        name=user.name,
        role=user.role,
        restaurant_id=ctx.restaurant_id,
        rider_id=ctx.rider_id,
    )
