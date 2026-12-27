from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import AuthContext, require_roles
from app.core.database import get_db
from app.core.exceptions import NotFoundError
from app.models.entities import Restaurant, UserRole
from app.schemas.api import RestaurantCreate, RestaurantOut

router = APIRouter(prefix="/api/restaurants", tags=["Restaurants"])


@router.get("", response_model=list[RestaurantOut])
def list_restaurants(db: Session = Depends(get_db)):
    rows = db.execute(select(Restaurant).order_by(Restaurant.created_at.desc()).limit(100)).scalars().all()
    return [RestaurantOut.model_validate(r) for r in rows]


@router.get("/{restaurant_id}", response_model=RestaurantOut)
def get_restaurant(restaurant_id: str, db: Session = Depends(get_db)):
    rest = db.get(Restaurant, restaurant_id)
    if rest is None:
        raise NotFoundError(f"Restaurant {restaurant_id} not found")
    return RestaurantOut.model_validate(rest)


@router.post("", response_model=RestaurantOut, status_code=201)
def create_restaurant(
    payload: RestaurantCreate,
    ctx: AuthContext = Depends(require_roles(UserRole.RESTAURANT.value, UserRole.ADMIN.value)),
    db: Session = Depends(get_db),
):
    rest = Restaurant(
        owner_user_id=ctx.user_id,
        name=payload.name,
        address=payload.address,
        lat=payload.lat,
        lng=payload.lng,
        avg_prep_minutes=payload.avg_prep_minutes,
    )
    db.add(rest)
    db.commit()
    db.refresh(rest)
    return RestaurantOut.model_validate(rest)
