from datetime import timedelta
from typing import Any

from sqlalchemy import and_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import is_postgres
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.core.logging import get_logger
from app.core.redis_client import redis_manager
from app.core.utils import ensure_utc, haversine_km, utcnow
from app.models.entities import (
    AssignmentStatus,
    OfferStatus,
    Order,
    OrderAssignment,
    OrderStatus,
    Restaurant,
    Rider,
    RiderOffer,
)
from app.services.events import enqueue_outbox_event, publish_live_order_update, record_order_event

logger = get_logger(__name__)


def _release_offer_capacity(db: Session, offer: RiderOffer, now) -> None:
    """Release reserved rider capacity for an offer exactly once."""
    res = db.execute(
        update(RiderOffer)
        .where(RiderOffer.id == offer.id, RiderOffer.capacity_released.is_(False))
        .values(capacity_released=True)
        .execution_options(synchronize_session=False)
    )
    if res.rowcount == 1:
        db.execute(
            update(Rider)
            .where(Rider.id == offer.rider_id, Rider.reserved_count > 0)
            .values(reserved_count=Rider.reserved_count - 1, updated_at=now)
            .execution_options(synchronize_session=False)
        )


def expire_stale_offers(db: Session, order_id: str | None = None, limit: int = 200) -> int:
    """Expire PENDING offers past expires_at, release reserved capacity, and queue reassignment."""
    now = utcnow()
    query = select(RiderOffer).where(
        RiderOffer.status == OfferStatus.PENDING.value,
        RiderOffer.expires_at <= now,
    )
    if order_id:
        query = query.where(RiderOffer.order_id == order_id)
    query = query.order_by(RiderOffer.expires_at.asc()).limit(limit)
    if is_postgres(db):
        query = query.with_for_update(skip_locked=True)

    stale_offers = db.execute(query).scalars().all()
    expired_offers: list[tuple[str, str]] = []

    for offer in stale_offers:
        res = db.execute(
            update(RiderOffer)
            .where(RiderOffer.id == offer.id, RiderOffer.status == OfferStatus.PENDING.value)
            .values(status=OfferStatus.EXPIRED.value, responded_at=now)
            .execution_options(synchronize_session=False)
        )
        if res.rowcount != 1:
            continue

        _release_offer_capacity(db, offer, now)
        expired_offers.append((offer.order_id, offer.id))

        order = db.get(Order, offer.order_id)
        if order and order.status == OrderStatus.READY.value and order.assigned_rider_id is None:
            order.assignment_status = AssignmentStatus.DISPATCHING.value
            order.updated_at = now
            record_order_event(
                db,
                order_id=order.id,
                event_type="OFFER_EXPIRED",
                payload={"offer_id": offer.id, "rider_id": offer.rider_id, "attempt_no": offer.attempt_no},
            )
            enqueue_outbox_event(
                db,
                event_type="DISPATCH_ORDER",
                aggregate_id=order.id,
                payload={"order_id": order.id, "trigger": "offer_expired", "expired_offer_id": offer.id},
            )
        else:
            record_order_event(
                db,
                order_id=offer.order_id,
                event_type="OFFER_EXPIRED",
                payload={"offer_id": offer.id, "rider_id": offer.rider_id},
            )

    if expired_offers:
        db.commit()
        for oid, off_id in expired_offers:
            publish_live_order_update(
                oid,
                "offer_expired",
                {"offer_id": off_id},
            )

    return len(expired_offers)


def _get_candidate_riders(
    db: Session,
    restaurant: Restaurant,
    excluded_rider_ids: set[str],
    now,
) -> list[tuple[Rider, float]]:
    """Return online, available riders with free capacity sorted nearest-first.

    Uses Redis GEO search as the fast primary index, with SQL fallback if Redis has no hits
    (e.g. cold cache after Redis restart).
    """
    settings = get_settings()
    cutoff = now - timedelta(seconds=settings.rider_offline_after_seconds)
    radius = settings.dispatch_search_radius_km

    nearby = redis_manager.find_nearby_riders(restaurant.lat, restaurant.lng, radius_km=radius, count=100)
    candidates: list[tuple[Rider, float]] = []

    if nearby:
        dist_map = {rid: dist for rid, dist in nearby if rid not in excluded_rider_ids}
        if dist_map:
            rows = db.execute(
                select(Rider).where(
                    Rider.id.in_(list(dist_map.keys())),
                    Rider.is_available.is_(True),
                    Rider.last_seen_at.is_not(None),
                    Rider.last_seen_at >= cutoff,
                    (Rider.reserved_count + Rider.active_count) < Rider.capacity,
                )
            ).scalars().all()
            for rider in rows:
                candidates.append((rider, dist_map[rider.id]))
            candidates.sort(key=lambda pair: (pair[1], pair[0].id))
            if candidates:
                return candidates

    # Fallback: query PostgreSQL/SQLite directly (handles cold Redis cache)
    rows = db.execute(
        select(Rider).where(
            Rider.is_available.is_(True),
            Rider.last_seen_at.is_not(None),
            Rider.last_seen_at >= cutoff,
            Rider.last_lat.is_not(None),
            Rider.last_lng.is_not(None),
            (Rider.reserved_count + Rider.active_count) < Rider.capacity,
        )
    ).scalars().all()

    for rider in rows:
        if rider.id in excluded_rider_ids:
            continue
        dist = haversine_km(restaurant.lat, restaurant.lng, rider.last_lat, rider.last_lng)
        if dist <= radius:
            candidates.append((rider, dist))

    candidates.sort(key=lambda pair: (pair[1], pair[0].id))
    return candidates


def dispatch_order(db: Session, order_id: str) -> dict[str, Any]:
    """Run concurrency-safe dispatch for one READY unassigned order.

    Guarantees:
    - Never changes order.status (restaurant preparation state stays READY).
    - Uses row locking + conditional atomic capacity reservation + DB partial unique index
      so concurrent workers can never create duplicate active offers or exceed rider capacity.
    """
    settings = get_settings()
    now = utcnow()

    # First expire any stale offers for this order so capacity is freed before re-selecting
    expire_stale_offers(db, order_id=order_id)

    order_stmt = select(Order).where(Order.id == order_id)
    if is_postgres(db):
        order_stmt = order_stmt.with_for_update()
    order = db.execute(order_stmt).scalar_one_or_none()
    if order is None:
        return {"result": "not_found", "order_id": order_id}

    if order.status != OrderStatus.READY.value:
        return {"result": "skipped_status", "order_id": order_id, "status": order.status}

    if order.assigned_rider_id is not None:
        return {"result": "already_assigned", "order_id": order_id, "rider_id": order.assigned_rider_id}

    # Check if already has an active assignment record
    existing_assignment = db.execute(
        select(OrderAssignment).where(OrderAssignment.order_id == order_id)
    ).scalar_one_or_none()
    if existing_assignment is not None:
        order.assigned_rider_id = existing_assignment.rider_id
        order.assignment_status = AssignmentStatus.ASSIGNED.value
        db.commit()
        return {"result": "already_assigned", "order_id": order_id, "rider_id": existing_assignment.rider_id}

    # Check if already has a valid pending offer
    existing_pending = db.execute(
        select(RiderOffer).where(
            RiderOffer.order_id == order_id,
            RiderOffer.status == OfferStatus.PENDING.value,
        )
    ).scalar_one_or_none()
    if existing_pending is not None:
        return {
            "result": "offer_already_pending",
            "order_id": order_id,
            "offer_id": existing_pending.id,
            "rider_id": existing_pending.rider_id,
        }

    if order.dispatch_attempts >= settings.dispatch_max_attempts:
        order.assignment_status = AssignmentStatus.NO_RIDER_AVAILABLE.value
        order.updated_at = now
        record_order_event(
            db,
            order_id=order.id,
            event_type="DISPATCH_EXHAUSTED",
            payload={"attempts": order.dispatch_attempts},
        )
        db.commit()
        publish_live_order_update(
            order.id,
            "no_rider_available",
            {"attempts": order.dispatch_attempts, "assignment_status": order.assignment_status},
        )
        return {"result": "max_attempts_reached", "order_id": order_id}

    restaurant = db.get(Restaurant, order.restaurant_id)
    if restaurant is None:
        return {"result": "restaurant_missing", "order_id": order_id}

    # Exclude riders who already got an offer for this order (rejected/expired)
    prior_offers = db.execute(select(RiderOffer).where(RiderOffer.order_id == order_id)).scalars().all()
    excluded_ids = {o.rider_id for o in prior_offers if o.status in (OfferStatus.REJECTED.value, OfferStatus.EXPIRED.value)}

    candidates = _get_candidate_riders(db, restaurant, excluded_ids, now)
    if not candidates:
        order.assignment_status = AssignmentStatus.NO_RIDER_AVAILABLE.value
        order.updated_at = now
        record_order_event(
            db,
            order_id=order.id,
            event_type="NO_RIDER_AVAILABLE",
            payload={"excluded_count": len(excluded_ids), "attempt_no": order.dispatch_attempts + 1},
        )
        db.commit()
        publish_live_order_update(
            order.id,
            "no_rider_available",
            {"assignment_status": order.assignment_status},
        )
        return {"result": "no_rider_available", "order_id": order_id}

    # Try candidates nearest-first; atomically reserve capacity via conditional UPDATE
    attempt_no = len(prior_offers) + 1
    ttl = settings.dispatch_offer_ttl_seconds
    expires_at = now + timedelta(seconds=ttl)

    for candidate, dist_km in candidates:
        cutoff = now - timedelta(seconds=settings.rider_offline_after_seconds)
        reserve_res = db.execute(
            update(Rider)
            .where(
                and_(
                    Rider.id == candidate.id,
                    Rider.is_available.is_(True),
                    Rider.last_seen_at.is_not(None),
                    Rider.last_seen_at >= cutoff,
                    (Rider.reserved_count + Rider.active_count) < Rider.capacity,
                )
            )
            .values(reserved_count=Rider.reserved_count + 1, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if reserve_res.rowcount != 1:
            continue

        offer = RiderOffer(
            order_id=order.id,
            rider_id=candidate.id,
            attempt_no=attempt_no,
            distance_km=round(dist_km, 3),
            status=OfferStatus.PENDING.value,
            created_at=now,
            expires_at=expires_at,
            capacity_released=False,
        )
        db.add(offer)
        order.assignment_status = AssignmentStatus.OFFERED.value
        order.dispatch_attempts = attempt_no
        order.updated_at = now
        record_order_event(
            db,
            order_id=order.id,
            event_type="OFFER_CREATED",
            payload={
                "rider_id": candidate.id,
                "attempt_no": attempt_no,
                "distance_km": round(dist_km, 3),
                "expires_at": expires_at.isoformat(),
            },
        )

        try:
            db.commit()
            db.refresh(offer)
        except IntegrityError as exc:
            # Another concurrent worker created a pending offer for this order first!
            db.rollback()
            logger.info("Concurrent dispatch conflict resolved cleanly", extra={"order_id": order.id})
            return {"result": "concurrent_offer_conflict", "order_id": order_id, "detail": str(exc.orig)}

        publish_live_order_update(
            order.id,
            "offer_created",
            {
                "offer_id": offer.id,
                "rider_id": candidate.id,
                "distance_km": round(dist_km, 3),
                "expires_at": expires_at.isoformat(),
                "assignment_status": order.assignment_status,
                "order_status": order.status,
            },
        )
        return {
            "result": "offered",
            "order_id": order_id,
            "offer_id": offer.id,
            "rider_id": candidate.id,
            "distance_km": round(dist_km, 3),
            "expires_at": expires_at.isoformat(),
        }

    # All candidates lost race for capacity
    order.assignment_status = AssignmentStatus.NO_RIDER_AVAILABLE.value
    order.updated_at = now
    db.commit()
    return {"result": "no_rider_capacity", "order_id": order_id}


def accept_offer(db: Session, rider_id: str, offer_id: str) -> dict[str, Any]:
    """Atomically accept a pending, non-expired rider offer.

    Prevents:
    - Double acceptance (conditional UPDATE on status='PENDING')
    - Late acceptance after expiration (expires_at > now + DB update check)
    - Duplicate active order assignment (OrderAssignment UNIQUE(order_id))
    - Capacity overrun (reserved_count atomically promoted to active_count)
    """
    now = utcnow()

    offer_stmt = select(RiderOffer).where(RiderOffer.id == offer_id)
    if is_postgres(db):
        offer_stmt = offer_stmt.with_for_update()
    offer = db.execute(offer_stmt).scalar_one_or_none()
    if offer is None:
        raise NotFoundError(f"Offer {offer_id} not found")

    if offer.rider_id != rider_id:
        raise ForbiddenError("This offer does not belong to the specified rider")

    if offer.status != OfferStatus.PENDING.value:
        raise ConflictError(
            f"Offer is already {offer.status}",
            code=f"OFFER_{offer.status}",
            details={"offer_id": offer.id, "status": offer.status},
        )

    expires_at = ensure_utc(offer.expires_at)
    if expires_at is not None and expires_at <= now:
        # Expire atomically and release capacity + enqueue reassignment
        res = db.execute(
            update(RiderOffer)
            .where(RiderOffer.id == offer.id, RiderOffer.status == OfferStatus.PENDING.value)
            .values(status=OfferStatus.EXPIRED.value, responded_at=now)
            .execution_options(synchronize_session=False)
        )
        if res.rowcount == 1:
            _release_offer_capacity(db, offer, now)
            order = db.get(Order, offer.order_id)
            if order and order.status == OrderStatus.READY.value and order.assigned_rider_id is None:
                order.assignment_status = AssignmentStatus.DISPATCHING.value
                order.updated_at = now
                record_order_event(
                    db,
                    order_id=order.id,
                    event_type="OFFER_EXPIRED",
                    payload={"offer_id": offer.id, "rider_id": rider_id, "reason": "late_accept_rejected"},
                )
                enqueue_outbox_event(
                    db,
                    event_type="DISPATCH_ORDER",
                    aggregate_id=order.id,
                    payload={"order_id": order.id, "trigger": "offer_expired_on_accept"},
                )
            db.commit()
        raise ConflictError(
            "Offer has expired and can no longer be accepted",
            code="OFFER_EXPIRED",
            details={"offer_id": offer.id, "expires_at": expires_at.isoformat()},
        )

    # Atomic conditional transition PENDING -> ACCEPTED
    accept_res = db.execute(
        update(RiderOffer)
        .where(
            and_(
                RiderOffer.id == offer.id,
                RiderOffer.rider_id == rider_id,
                RiderOffer.status == OfferStatus.PENDING.value,
                RiderOffer.expires_at > now,
            )
        )
        .values(status=OfferStatus.ACCEPTED.value, responded_at=now, capacity_released=True)
        .execution_options(synchronize_session=False)
    )
    if accept_res.rowcount != 1:
        db.rollback()
        raise ConflictError("Offer could not be accepted (already processed or expired)", code="OFFER_CONFLICT")

    # Lock order
    order_stmt = select(Order).where(Order.id == offer.order_id)
    if is_postgres(db):
        order_stmt = order_stmt.with_for_update()
    order = db.execute(order_stmt).scalar_one_or_none()
    if order is None:
        db.rollback()
        raise NotFoundError(f"Order {offer.order_id} not found")

    if order.status != OrderStatus.READY.value:
        db.rollback()
        raise ConflictError(
            f"Order cannot be accepted in status {order.status}",
            code="ORDER_NOT_READY",
        )

    if order.assigned_rider_id is not None:
        db.rollback()
        raise ConflictError("Order is already assigned to a rider", code="ALREADY_ASSIGNED")

    # Promote rider reserved slot -> active slot atomically
    rider_res = db.execute(
        update(Rider)
        .where(
            and_(
                Rider.id == rider_id,
                Rider.reserved_count > 0,
                Rider.active_count < Rider.capacity,
            )
        )
        .values(
            reserved_count=Rider.reserved_count - 1,
            active_count=Rider.active_count + 1,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    if rider_res.rowcount != 1:
        db.rollback()
        raise ConflictError("Rider capacity invariant prevented acceptance", code="CAPACITY_EXCEEDED")

    assignment = OrderAssignment(
        order_id=order.id,
        rider_id=rider_id,
        offer_id=offer.id,
        is_active=True,
        assigned_at=now,
    )
    db.add(assignment)

    # IMPORTANT: Assigning rider MUST NOT change order.status (remains READY until PICKED_UP)
    order.assigned_rider_id = rider_id
    order.assignment_status = AssignmentStatus.ASSIGNED.value
    order.assigned_at = now
    order.updated_at = now

    record_order_event(
        db,
        order_id=order.id,
        event_type="RIDER_ASSIGNED",
        actor_id=rider_id,
        actor_role="rider",
        payload={
            "offer_id": offer.id,
            "rider_id": rider_id,
            "distance_km": offer.distance_km,
            "order_status": order.status,
        },
    )

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ConflictError("Duplicate assignment prevented by database constraint", code="DUPLICATE_ASSIGNMENT")

    publish_live_order_update(
        order.id,
        "rider_assigned",
        {
            "rider_id": rider_id,
            "offer_id": offer.id,
            "order_status": order.status,
            "assignment_status": order.assignment_status,
        },
    )

    return {
        "offer_id": offer.id,
        "order_id": order.id,
        "rider_id": rider_id,
        "offer_status": OfferStatus.ACCEPTED.value,
        "order_status": order.status,
        "assignment_status": order.assignment_status,
        "message": "Offer accepted and rider assigned",
    }


def reject_offer(db: Session, rider_id: str, offer_id: str) -> dict[str, Any]:
    """Reject a pending offer, release reserved capacity, and queue immediate reassignment."""
    now = utcnow()
    offer = db.get(RiderOffer, offer_id)
    if offer is None:
        raise NotFoundError(f"Offer {offer_id} not found")
    if offer.rider_id != rider_id:
        raise ForbiddenError("This offer does not belong to the specified rider")
    if offer.status != OfferStatus.PENDING.value:
        raise ConflictError(f"Offer is already {offer.status}", code=f"OFFER_{offer.status}")

    res = db.execute(
        update(RiderOffer)
        .where(RiderOffer.id == offer.id, RiderOffer.status == OfferStatus.PENDING.value)
        .values(status=OfferStatus.REJECTED.value, responded_at=now)
        .execution_options(synchronize_session=False)
    )
    if res.rowcount != 1:
        raise ConflictError("Offer could not be rejected", code="OFFER_CONFLICT")

    _release_offer_capacity(db, offer, now)

    order = db.get(Order, offer.order_id)
    if order and order.status == OrderStatus.READY.value and order.assigned_rider_id is None:
        order.assignment_status = AssignmentStatus.DISPATCHING.value
        order.updated_at = now
        record_order_event(
            db,
            order_id=order.id,
            event_type="OFFER_REJECTED",
            actor_id=rider_id,
            actor_role="rider",
            payload={"offer_id": offer.id, "rider_id": rider_id},
        )
        enqueue_outbox_event(
            db,
            event_type="DISPATCH_ORDER",
            aggregate_id=order.id,
            payload={"order_id": order.id, "trigger": "offer_rejected", "rejected_offer_id": offer.id},
        )

    db.commit()

    publish_live_order_update(
        offer.order_id,
        "offer_rejected",
        {"offer_id": offer.id, "rider_id": rider_id},
    )

    return {
        "offer_id": offer.id,
        "order_id": offer.order_id,
        "rider_id": rider_id,
        "offer_status": OfferStatus.REJECTED.value,
        "order_status": order.status if order else "UNKNOWN",
        "assignment_status": order.assignment_status if order else "UNKNOWN",
        "message": "Offer rejected; reassignment queued",
    }
