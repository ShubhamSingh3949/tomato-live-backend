from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.utils import ensure_utc, utcnow
from app.models.entities import (
    AssignmentStatus,
    OfferStatus,
    Order,
    OrderStatus,
    PaymentStatus,
    Restaurant,
    Rider,
    RiderOffer,
)
from app.schemas.api import SupportAskResponse
from app.services.eta import compute_order_eta, is_rider_online


def answer_support_question(db: Session, order_id: str, question: str) -> SupportAskResponse:
    """Strictly factual, evidence-grounded support assistant backed by real database state.

    Never invents order status, rider coordinates, or ETA values.
    """
    order = db.get(Order, order_id)
    if order is None:
        return SupportAskResponse(
            order_id=order_id,
            question=question,
            answer="Order data is unavailable: no order with this ID was found in the database.",
            delay_classification="UNAVAILABLE",
            evidence={"order_found": False},
            grounded=True,
        )

    now = utcnow()
    restaurant = db.get(Restaurant, order.restaurant_id)
    rider = db.get(Rider, order.assigned_rider_id) if order.assigned_rider_id else None
    offers = db.execute(
        select(RiderOffer).where(RiderOffer.order_id == order.id).order_by(RiderOffer.attempt_no.asc())
    ).scalars().all()

    eta = compute_order_eta(order, restaurant, rider)
    rider_online = is_rider_online(rider, now) if rider else None

    age_minutes = round((now - ensure_utc(order.created_at)).total_seconds() / 60.0, 1)
    accepted_wait = (
        round((now - ensure_utc(order.accepted_at)).total_seconds() / 60.0, 1)
        if order.accepted_at and order.status == OrderStatus.ACCEPTED.value
        else None
    )
    ready_wait = (
        round((now - ensure_utc(order.ready_at)).total_seconds() / 60.0, 1)
        if order.ready_at and order.status == OrderStatus.READY.value
        else None
    )
    pickup_wait = (
        round((now - ensure_utc(order.picked_up_at)).total_seconds() / 60.0, 1)
        if order.picked_up_at and order.status == OrderStatus.PICKED_UP.value
        else None
    )

    expired_offers = sum(1 for o in offers if o.status == OfferStatus.EXPIRED.value)
    rejected_offers = sum(1 for o in offers if o.status == OfferStatus.REJECTED.value)
    pending_offers = sum(1 for o in offers if o.status == OfferStatus.PENDING.value)

    prep_sla = float(restaurant.avg_prep_minutes if restaurant else 12)

    # Classify delay strictly from recorded timestamps & offer history
    if order.status == OrderStatus.DELIVERED.value:
        classification = "DELIVERED"
    elif order.status == OrderStatus.CANCELLED.value:
        classification = "CANCELLED"
    elif order.payment_status != PaymentStatus.SUCCEEDED.value and order.status == OrderStatus.PLACED.value:
        classification = "PAYMENT_PENDING"
    elif order.status == OrderStatus.PLACED.value:
        classification = "RESTAURANT_ACCEPTANCE_DELAY" if age_minutes > 5 else "ON_TRACK"
    elif order.status == OrderStatus.ACCEPTED.value:
        classification = "RESTAURANT_PREP_DELAY" if (accepted_wait or 0) > prep_sla else "ON_TRACK"
    elif order.status == OrderStatus.READY.value:
        if order.assigned_rider_id is None:
            if order.assignment_status == AssignmentStatus.NO_RIDER_AVAILABLE.value or (ready_wait or 0) > 2 or expired_offers > 0:
                classification = "RIDER_ASSIGNMENT_DELAY"
            else:
                classification = "AWAITING_RIDER_ASSIGNMENT"
        elif (ready_wait or 0) > 8:
            classification = "PICKUP_DELAY"
        else:
            classification = "ON_TRACK"
    elif order.status == OrderStatus.PICKED_UP.value:
        if rider and not rider_online:
            classification = "DELIVERY_TRACKING_STALE"
        elif eta and eta.minutes is not None and (pickup_wait or 0) > max(20.0, eta.minutes + 10.0):
            classification = "DELIVERY_DELAY"
        else:
            classification = "ON_TRACK"
    else:
        classification = "ON_TRACK"

    evidence: dict[str, Any] = {
        "order_found": True,
        "order_status": order.status,
        "payment_status": order.payment_status,
        "assignment_status": order.assignment_status,
        "restaurant_name": restaurant.name if restaurant else None,
        "order_age_minutes": age_minutes,
        "total_offers": len(offers),
        "expired_offers": expired_offers,
        "rejected_offers": rejected_offers,
        "pending_offers": pending_offers,
        "assigned_rider_id": order.assigned_rider_id,
        "rider_online": rider_online,
        "rider_last_location": (
            {"lat": rider.last_lat, "lng": rider.last_lng, "last_seen_at": rider.last_seen_at.isoformat()}
            if rider and rider.last_lat is not None and rider.last_lng is not None and rider.last_seen_at is not None
            else None
        ),
        "eta": eta.model_dump() if eta else None,
        "event_count": len(order.events),
    }

    q_lower = question.lower()
    parts: list[str] = [f"Order {order.id} is currently {order.status} (payment: {order.payment_status}, dispatch: {order.assignment_status})."]

    if "where" in q_lower and "rider" in q_lower:
        if not rider:
            parts.append("No rider is currently assigned to this order, so rider location is unavailable.")
        elif rider.last_lat is None or rider.last_lng is None or rider.last_seen_at is None:
            parts.append(f"Rider {rider.id} is assigned, but no location ping has been recorded yet.")
        else:
            status_word = "online" if rider_online else "offline (last ping older than 60s)"
            parts.append(
                f"Assigned rider {rider.id} is {status_word} at coordinates ({rider.last_lat:.5f}, {rider.last_lng:.5f}), "
                f"last updated at {rider.last_seen_at.isoformat()}."
            )
    elif "late" in q_lower or "delay" in q_lower or "why" in q_lower:
        if classification == "PAYMENT_PENDING":
            parts.append("The order has not been accepted yet because payment is still pending.")
        elif classification == "RESTAURANT_ACCEPTANCE_DELAY":
            parts.append(f"Payment is complete, but the restaurant has not accepted the order after {age_minutes} minutes.")
        elif classification == "RESTAURANT_PREP_DELAY":
            parts.append(
                f"Delay cause: restaurant preparation delay. The order has been in ACCEPTED state for {accepted_wait} minutes "
                f"(average prep time: {int(prep_sla)} minutes)."
            )
        elif classification == "RIDER_ASSIGNMENT_DELAY":
            reason_bits = []
            if expired_offers:
                reason_bits.append(f"{expired_offers} offer(s) expired")
            if rejected_offers:
                reason_bits.append(f"{rejected_offers} offer(s) rejected")
            if order.assignment_status == AssignmentStatus.NO_RIDER_AVAILABLE.value:
                reason_bits.append("no eligible online rider with free capacity was found")
            detail = "; ".join(reason_bits) if reason_bits else f"waiting {ready_wait} minutes since READY"
            parts.append(f"Delay cause: rider assignment delay ({detail}).")
        elif classification == "PICKUP_DELAY":
            parts.append(f"Delay cause: rider {order.assigned_rider_id} is assigned, waiting {ready_wait} minutes for pickup since READY.")
        elif classification == "DELIVERY_TRACKING_STALE":
            parts.append(
                f"Delivery tracking warning: rider {order.assigned_rider_id} has not sent a location update in over 60 seconds, "
                "so live location may be stale."
            )
        elif classification == "DELIVERY_DELAY":
            parts.append(f"Delay cause: delivery delay ({pickup_wait} minutes elapsed since pickup).")
        elif classification == "DELIVERED":
            parts.append(f"This order was already delivered at {order.delivered_at.isoformat() if order.delivered_at else 'unknown time'}.")
        elif classification == "CANCELLED":
            parts.append(f"This order was cancelled. Reason: {order.cancellation_reason or 'not recorded'}.")
        else:
            parts.append("No delay is indicated by current order timestamps and offer records; the order appears on track.")
    else:
        if restaurant:
            parts.append(f"Restaurant: {restaurant.name}.")
        if rider:
            if rider.last_lat is not None and rider.last_lng is not None:
                parts.append(
                    f"Assigned rider {rider.id} ({'online' if rider_online else 'offline'}) last seen at "
                    f"({rider.last_lat:.5f}, {rider.last_lng:.5f})."
                )
            else:
                parts.append(f"Assigned rider {rider.id} is assigned; location ping is unavailable.")
        elif order.status == OrderStatus.READY.value:
            parts.append(
                f"Rider assignment is in progress (attempts: {len(offers)}, pending: {pending_offers}, "
                f"expired: {expired_offers}, rejected: {rejected_offers})."
            )

    if eta and eta.minutes is not None:
        parts.append(f"Estimated ETA: {eta.minutes} min ({eta.distance_km} km, fallback Haversine model — not live traffic).")

    return SupportAskResponse(
        order_id=order.id,
        question=question,
        answer=" ".join(parts),
        delay_classification=classification,
        evidence=evidence,
        grounded=True,
    )
