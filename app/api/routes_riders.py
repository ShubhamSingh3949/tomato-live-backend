from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import AuthContext, get_current_user
from app.core.database import get_db
from app.core.exceptions import ForbiddenError, NotFoundError
from app.core.redis_client import redis_manager
from app.models.entities import OfferStatus, Rider, RiderOffer, UserRole
from app.schemas.api import (
    OfferActionResponse,
    OfferItemOut,
    RiderAvailabilityRequest,
    RiderLocationRequest,
    RiderOffersResponse,
    RiderOut,
)
from app.services.dispatch import accept_offer, expire_stale_offers, reject_offer
from app.services.eta import is_rider_online
from app.services.location import ingest_rider_location

router = APIRouter(prefix="/api/riders", tags=["Riders & Dispatch"])


def _ensure_rider_access(ctx: AuthContext, rider_id: str) -> None:
    if ctx.role == UserRole.ADMIN.value:
        return
    if ctx.role == UserRole.RIDER.value and ctx.rider_id == rider_id:
        return
    raise ForbiddenError("Not authorized to access or act on behalf of this rider")


@router.get("/{rider_id}", response_model=RiderOut)
def get_rider(
    rider_id: str,
    ctx: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if ctx.role not in (UserRole.ADMIN.value, UserRole.RESTAURANT.value) and ctx.rider_id != rider_id:
        raise ForbiddenError("Not authorized to view this rider")
    rider = db.get(Rider, rider_id)
    if rider is None:
        raise NotFoundError(f"Rider {rider_id} not found")
    return RiderOut(
        id=rider.id,
        name=rider.name,
        capacity=rider.capacity,
        reserved_count=rider.reserved_count,
        active_count=rider.active_count,
        available_capacity=max(0, rider.capacity - rider.reserved_count - rider.active_count),
        is_available=rider.is_available,
        is_online=is_rider_online(rider),
        last_lat=rider.last_lat,
        last_lng=rider.last_lng,
        last_seen_at=rider.last_seen_at,
    )


@router.post("/{rider_id}/availability", response_model=RiderOut)
def update_availability(
    rider_id: str,
    payload: RiderAvailabilityRequest,
    ctx: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_rider_access(ctx, rider_id)
    rider = db.get(Rider, rider_id)
    if rider is None:
        raise NotFoundError(f"Rider {rider_id} not found")
    rider.is_available = payload.is_available
    db.commit()
    db.refresh(rider)
    if not payload.is_available:
        redis_manager.remove_rider_from_geo(rider.id)
    elif rider.last_lat is not None and rider.last_lng is not None and rider.last_seen_at is not None:
        redis_manager.update_rider_location(
            rider.id, rider.last_lat, rider.last_lng, rider.last_seen_at.isoformat(), True
        )
    return RiderOut(
        id=rider.id,
        name=rider.name,
        capacity=rider.capacity,
        reserved_count=rider.reserved_count,
        active_count=rider.active_count,
        available_capacity=max(0, rider.capacity - rider.reserved_count - rider.active_count),
        is_available=rider.is_available,
        is_online=is_rider_online(rider),
        last_lat=rider.last_lat,
        last_lng=rider.last_lng,
        last_seen_at=rider.last_seen_at,
    )


@router.post("/{rider_id}/location")
def update_location(
    rider_id: str,
    payload: RiderLocationRequest,
    ctx: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_rider_access(ctx, rider_id)
    return ingest_rider_location(
        db=db,
        rider_id=rider_id,
        lat=payload.lat,
        lng=payload.lng,
        timestamp=payload.timestamp,
    )


@router.get("/{rider_id}/offers", response_model=RiderOffersResponse)
def get_rider_offers(
    rider_id: str,
    ctx: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_rider_access(ctx, rider_id)
    rider = db.get(Rider, rider_id)
    if rider is None:
        raise NotFoundError(f"Rider {rider_id} not found")

    # Proactively clean up any expired offers so callers only see live pending offers
    expire_stale_offers(db)

    offers = db.execute(
        select(RiderOffer)
        .where(RiderOffer.rider_id == rider_id, RiderOffer.status == OfferStatus.PENDING.value)
        .order_by(RiderOffer.created_at.desc())
    ).scalars().all()

    return RiderOffersResponse(
        offers=[
            OfferItemOut(
                offer_id=o.id,
                order_id=o.order_id,
                rider_id=o.rider_id,
                status=o.status,
                attempt_no=o.attempt_no,
                distance_km=o.distance_km,
                expires_at=o.expires_at,
                created_at=o.created_at,
            )
            for o in offers
        ]
    )


@router.post("/{rider_id}/offers/{offer_id}/accept", response_model=OfferActionResponse)
def accept_rider_offer(
    rider_id: str,
    offer_id: str,
    ctx: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_rider_access(ctx, rider_id)
    result = accept_offer(db=db, rider_id=rider_id, offer_id=offer_id)
    return OfferActionResponse(**result)


@router.post("/{rider_id}/offers/{offer_id}/reject", response_model=OfferActionResponse)
def reject_rider_offer(
    rider_id: str,
    offer_id: str,
    ctx: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_rider_access(ctx, rider_id)
    result = reject_offer(db=db, rider_id=rider_id, offer_id=offer_id)
    return OfferActionResponse(**result)
