from typing import Any

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.redis_client import redis_manager
from app.core.utils import ensure_utc, estimate_travel_minutes, haversine_km, utcnow
from app.models.entities import Order, OrderStatus, Restaurant, Rider
from app.schemas.api import EtaInfo, OrderEventOut, OrderOut, decimal_to_float


def is_rider_online(rider: Rider | None, now=None) -> bool:
    if rider is None or not rider.is_available or rider.last_seen_at is None:
        return False
    settings = get_settings()
    ref = now or utcnow()
    last_seen = ensure_utc(rider.last_seen_at)
    age = (ref - last_seen).total_seconds()
    return age <= settings.rider_offline_after_seconds


def compute_order_eta(order: Order, restaurant: Restaurant | None, rider: Rider | None) -> EtaInfo | None:
    settings = get_settings()
    if order.status in (OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value):
        return None

    speed = settings.eta_avg_speed_kmh

    if restaurant is None:
        return EtaInfo(
            minutes=None,
            distance_km=None,
            speed_kmh=speed,
            note="Restaurant coordinates unavailable; ETA cannot be computed.",
        )

    rest_to_cust_km = haversine_km(restaurant.lat, restaurant.lng, order.delivery_lat, order.delivery_lng)

    if order.status == OrderStatus.PICKED_UP.value:
        if rider and rider.last_lat is not None and rider.last_lng is not None:
            dist = haversine_km(rider.last_lat, rider.last_lng, order.delivery_lat, order.delivery_lng)
        else:
            dist = rest_to_cust_km
        mins = estimate_travel_minutes(dist, speed)
        return EtaInfo(minutes=round(mins, 1), distance_km=round(dist, 2), speed_kmh=speed)

    prep_mins = float(restaurant.avg_prep_minutes or settings.eta_prep_default_minutes)
    if order.status == OrderStatus.READY.value:
        prep_mins = 0.0

    rider_to_rest_km = 0.0
    rider_to_rest_mins = 0.0
    if rider and rider.last_lat is not None and rider.last_lng is not None:
        rider_to_rest_km = haversine_km(rider.last_lat, rider.last_lng, restaurant.lat, restaurant.lng)
        rider_to_rest_mins = estimate_travel_minutes(rider_to_rest_km, speed)
    elif order.status == OrderStatus.READY.value:
        rider_to_rest_mins = settings.eta_pickup_buffer_minutes

    delivery_mins = estimate_travel_minutes(rest_to_cust_km, speed)
    total_mins = max(prep_mins, rider_to_rest_mins) + delivery_mins
    total_km = rider_to_rest_km + rest_to_cust_km

    return EtaInfo(minutes=round(total_mins, 1), distance_km=round(total_km, 2), speed_kmh=speed)


def get_rider_location_snapshot(rider: Rider | None) -> dict[str, Any] | None:
    if rider is None:
        return None
    cached = redis_manager.get_rider_location(rider.id)
    if cached:
        return {
            "rider_id": rider.id,
            "lat": cached["lat"],
            "lng": cached["lng"],
            "updated_at": cached["updated_at"],
            "is_online": is_rider_online(rider),
            "source": "redis",
        }
    if rider.last_lat is not None and rider.last_lng is not None:
        return {
            "rider_id": rider.id,
            "lat": rider.last_lat,
            "lng": rider.last_lng,
            "updated_at": rider.last_seen_at.isoformat() if rider.last_seen_at else None,
            "is_online": is_rider_online(rider),
            "source": "db",
        }
    return None


def serialize_order(db: Session, order: Order, include_events: bool = True) -> OrderOut:
    restaurant = db.get(Restaurant, order.restaurant_id)
    rider = db.get(Rider, order.assigned_rider_id) if order.assigned_rider_id else None
    eta = compute_order_eta(order, restaurant, rider)
    rider_loc = get_rider_location_snapshot(rider)

    events_out: list[OrderEventOut] = []
    if include_events:
        events_out = [
            OrderEventOut(
                id=e.id,
                event_type=e.event_type,
                actor_id=e.actor_id,
                actor_role=e.actor_role,
                payload=e.payload or {},
                created_at=e.created_at,
            )
            for e in order.events
        ]

    return OrderOut(
        id=order.id,
        customer_id=order.customer_id,
        restaurant_id=order.restaurant_id,
        assigned_rider_id=order.assigned_rider_id,
        status=order.status,
        payment_status=order.payment_status,
        assignment_status=order.assignment_status,
        total=decimal_to_float(order.total),
        currency=order.currency,
        items=order.items_json or [],
        delivery_lat=order.delivery_lat,
        delivery_lng=order.delivery_lng,
        delivery_address=order.delivery_address,
        dispatch_attempts=order.dispatch_attempts,
        eta=eta,
        rider_location=rider_loc,
        created_at=order.created_at,
        updated_at=order.updated_at,
        accepted_at=order.accepted_at,
        ready_at=order.ready_at,
        assigned_at=order.assigned_at,
        picked_up_at=order.picked_up_at,
        delivered_at=order.delivered_at,
        cancelled_at=order.cancelled_at,
        events=events_out,
    )
