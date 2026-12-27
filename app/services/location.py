from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError
from app.core.redis_client import redis_manager
from app.core.utils import ensure_utc, utcnow
from app.models.entities import Order, OrderStatus, Restaurant, Rider
from app.services.eta import compute_order_eta
from app.services.events import publish_live_order_update


def ingest_rider_location(
    db: Session,
    rider_id: str,
    lat: float,
    lng: float,
    timestamp: datetime | None = None,
) -> dict[str, Any]:
    """Store rider's latest coordinates in DB + Redis GEO and notify subscribed orders."""
    rider = db.get(Rider, rider_id)
    if rider is None:
        raise NotFoundError(f"Rider {rider_id} not found")

    now = utcnow()
    ping_ts = ensure_utc(timestamp) if timestamp else now
    # Guard against future timestamps skewing offline checks
    if ping_ts > now:
        ping_ts = now

    rider.last_lat = lat
    rider.last_lng = lng
    rider.last_seen_at = ping_ts
    rider.updated_at = now
    db.commit()
    db.refresh(rider)

    redis_manager.update_rider_location(
        rider_id=rider.id,
        lat=lat,
        lng=lng,
        timestamp_iso=ping_ts.isoformat(),
        is_available=rider.is_available,
    )

    # Notify live tracking subscribers for active orders assigned to this rider
    active_orders = db.execute(
        select(Order).where(
            Order.assigned_rider_id == rider.id,
            Order.status.in_([OrderStatus.READY.value, OrderStatus.PICKED_UP.value]),
        )
    ).scalars().all()

    for order in active_orders:
        restaurant = db.get(Restaurant, order.restaurant_id)
        eta = compute_order_eta(order, restaurant, rider)
        publish_live_order_update(
            order.id,
            "rider_location",
            {
                "rider_id": rider.id,
                "lat": lat,
                "lng": lng,
                "updated_at": ping_ts.isoformat(),
                "eta": eta.model_dump() if eta else None,
            },
        )

    return {
        "rider_id": rider.id,
        "lat": lat,
        "lng": lng,
        "updated_at": ping_ts.isoformat(),
        "is_available": rider.is_available,
        "active_orders_notified": len(active_orders),
    }
