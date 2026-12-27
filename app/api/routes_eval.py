import uuid

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import ForbiddenError
from app.core.redis_client import redis_manager
from app.core.security import create_access_token, hash_password
from app.core.utils import utcnow
from app.models.entities import Restaurant, Rider, User, UserRole
from app.schemas.api import EvalActorRecord, EvalActorsRequest, EvalActorsResponse

router = APIRouter(prefix="/api/eval", tags=["Evaluator Helpers"])


@router.post("/actors", response_model=EvalActorsResponse, status_code=201)
def create_eval_actors(payload: EvalActorsRequest, db: Session = Depends(get_db)):
    settings = get_settings()
    if not settings.eval_enabled:
        raise ForbiddenError("Evaluator helper endpoint is disabled (EVAL_ENABLED=false)", code="EVAL_DISABLED")

    batch = uuid.uuid4().hex[:8]
    now = utcnow()
    default_pw_hash = hash_password(f"eval-{batch}")

    # Admin token for evaluator orchestration
    admin_user = User(
        email=f"admin-{batch}@tomato.eval",
        name=f"Eval Admin {batch}",
        password_hash=default_pw_hash,
        role=UserRole.ADMIN.value,
    )
    db.add(admin_user)
    db.flush()
    admin_token = create_access_token(admin_user.id, UserRole.ADMIN.value)

    riders_out: list[EvalActorRecord] = []
    restaurants_out: list[EvalActorRecord] = []
    customers_out: list[EvalActorRecord] = []

    for i in range(payload.riders):
        lat = round(payload.near.lat + (i * 0.002), 6)
        lng = round(payload.near.lng + (i * 0.002), 6)
        user = User(
            email=f"rider-{batch}-{i}@tomato.eval",
            name=f"Eval Rider {i + 1}",
            password_hash=default_pw_hash,
            role=UserRole.RIDER.value,
        )
        db.add(user)
        db.flush()

        rider = Rider(
            user_id=user.id,
            name=user.name,
            capacity=payload.rider_capacity,
            reserved_count=0,
            active_count=0,
            is_available=True,
            last_lat=lat,
            last_lng=lng,
            last_seen_at=now,
        )
        db.add(rider)
        db.flush()

        token = create_access_token(user.id, UserRole.RIDER.value, extra_claims={"rider_id": rider.id})
        riders_out.append(
            EvalActorRecord(
                id=rider.id,
                user_id=user.id,
                email=user.email,
                name=user.name,
                token=token,
                capacity=rider.capacity,
                lat=lat,
                lng=lng,
            )
        )

    for i in range(payload.restaurants):
        lat = round(payload.near.lat + (i * 0.001), 6)
        lng = round(payload.near.lng + (i * 0.001), 6)
        user = User(
            email=f"rest-{batch}-{i}@tomato.eval",
            name=f"Eval Kitchen {i + 1}",
            password_hash=default_pw_hash,
            role=UserRole.RESTAURANT.value,
        )
        db.add(user)
        db.flush()

        rest = Restaurant(
            owner_user_id=user.id,
            name=f"Eval Kitchen {i + 1} ({batch})",
            lat=lat,
            lng=lng,
            avg_prep_minutes=12,
        )
        db.add(rest)
        db.flush()

        token = create_access_token(user.id, UserRole.RESTAURANT.value, extra_claims={"restaurant_id": rest.id})
        restaurants_out.append(
            EvalActorRecord(
                id=rest.id,
                user_id=user.id,
                email=user.email,
                name=rest.name,
                token=token,
                lat=lat,
                lng=lng,
            )
        )

    for i in range(payload.customers):
        user = User(
            email=f"cust-{batch}-{i}@tomato.eval",
            name=f"Eval Customer {i + 1}",
            password_hash=default_pw_hash,
            role=UserRole.CUSTOMER.value,
        )
        db.add(user)
        db.flush()

        token = create_access_token(user.id, UserRole.CUSTOMER.value)
        customers_out.append(
            EvalActorRecord(
                id=user.id,
                user_id=user.id,
                email=user.email,
                name=user.name,
                token=token,
            )
        )

    db.commit()

    # Seed initial rider locations into Redis GEO index
    for r in riders_out:
        redis_manager.update_rider_location(
            rider_id=r.id,
            lat=r.lat,
            lng=r.lng,
            timestamp_iso=now.isoformat(),
            is_available=True,
        )

    return EvalActorsResponse(
        riders=riders_out,
        restaurants=restaurants_out,
        customers=customers_out,
        admin_token=admin_token,
    )
