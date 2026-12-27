from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.database import is_postgres
from app.core.exceptions import ConflictError, ForbiddenError, UnprocessableError
from app.core.utils import utcnow
from app.models.entities import (
    AssignmentStatus,
    OfferStatus,
    Order,
    OrderAssignment,
    OrderStatus,
    PaymentStatus,
    Rider,
    RiderOffer,
    UserRole,
)
from app.services.events import enqueue_outbox_event, publish_live_order_update, record_order_event

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    OrderStatus.PLACED.value: {OrderStatus.ACCEPTED.value, OrderStatus.CANCELLED.value},
    OrderStatus.ACCEPTED.value: {OrderStatus.READY.value, OrderStatus.CANCELLED.value},
    OrderStatus.READY.value: {OrderStatus.PICKED_UP.value, OrderStatus.CANCELLED.value},
    OrderStatus.PICKED_UP.value: {OrderStatus.DELIVERED.value},
    OrderStatus.DELIVERED.value: set(),
    OrderStatus.CANCELLED.value: set(),
}


def validate_transition(current_status: str, target_status: str) -> None:
    if current_status == target_status:
        return
    allowed = ALLOWED_TRANSITIONS.get(current_status, set())
    if target_status not in allowed:
        raise ConflictError(
            f"Invalid order status transition from {current_status} to {target_status}",
            code="INVALID_TRANSITION",
            details={"from": current_status, "to": target_status, "allowed": sorted(allowed)},
        )


def _check_actor_permission(
    actor_role: str,
    actor_id: str,
    order: Order,
    target_status: str,
    actor_restaurant_id: str | None,
    actor_rider_id: str | None,
) -> None:
    if actor_role == UserRole.ADMIN.value:
        return

    if target_status in (OrderStatus.ACCEPTED.value, OrderStatus.READY.value):
        if actor_role != UserRole.RESTAURANT.value or actor_restaurant_id != order.restaurant_id:
            raise ForbiddenError("Only the restaurant owning this order (or admin) can accept or mark ready")
        return

    if target_status in (OrderStatus.PICKED_UP.value, OrderStatus.DELIVERED.value):
        if actor_role == UserRole.RIDER.value and actor_rider_id == order.assigned_rider_id:
            return
        raise ForbiddenError("Only the assigned rider (or admin) can pick up or deliver this order")

    if target_status == OrderStatus.CANCELLED.value:
        if actor_role == UserRole.CUSTOMER.value and actor_id == order.customer_id:
            return
        if actor_role == UserRole.RESTAURANT.value and actor_restaurant_id == order.restaurant_id:
            return
        raise ForbiddenError("Not authorized to cancel this order")

    raise ForbiddenError("Not authorized for this order status transition")


def transition_order_status(
    db: Session,
    order_id: str,
    target_status: str,
    actor_id: str,
    actor_role: str,
    actor_restaurant_id: str | None = None,
    actor_rider_id: str | None = None,
    reason: str | None = None,
) -> tuple[Order, bool]:
    """Transactionally validate and apply an order state transition.

    Returns (order, changed). Duplicate same-state requests are idempotent and do not duplicate events.
    """
    stmt = select(Order).where(Order.id == order_id)
    if is_postgres(db):
        stmt = stmt.with_for_update()
    order = db.execute(stmt).scalar_one_or_none()
    if order is None:
        from app.core.exceptions import NotFoundError
        raise NotFoundError(f"Order {order_id} not found")

    _check_actor_permission(actor_role, actor_id, order, target_status, actor_restaurant_id, actor_rider_id)

    # Idempotent same-state handling
    if order.status == target_status:
        return order, False

    validate_transition(order.status, target_status)

    now = utcnow()

    if target_status == OrderStatus.ACCEPTED.value:
        if order.payment_status != PaymentStatus.SUCCEEDED.value:
            raise UnprocessableError(
                "Order cannot be accepted before payment succeeds",
                code="PAYMENT_REQUIRED",
            )
        order.accepted_at = now

    elif target_status == OrderStatus.READY.value:
        order.ready_at = now
        if order.assignment_status == AssignmentStatus.UNASSIGNED.value:
            order.assignment_status = AssignmentStatus.DISPATCHING.value
        # Write dispatch trigger to transactional outbox (same DB commit!)
        enqueue_outbox_event(
            db,
            event_type="DISPATCH_ORDER",
            aggregate_id=order.id,
            payload={"order_id": order.id, "trigger": "order_ready"},
        )

    elif target_status == OrderStatus.PICKED_UP.value:
        if not order.assigned_rider_id:
            raise ConflictError("Order cannot be marked PICKED_UP before a rider is assigned", code="RIDER_REQUIRED")
        order.picked_up_at = now

    elif target_status == OrderStatus.DELIVERED.value:
        order.delivered_at = now
        # Release active rider slot and close assignment
        assignment = db.execute(
            select(OrderAssignment).where(OrderAssignment.order_id == order.id, OrderAssignment.is_active.is_(True))
        ).scalar_one_or_none()
        if assignment:
            assignment.is_active = False
            assignment.completed_at = now
            db.execute(
                update(Rider)
                .where(Rider.id == assignment.rider_id, Rider.active_count > 0)
                .values(active_count=Rider.active_count - 1, updated_at=now)
                .execution_options(synchronize_session=False)
            )

    elif target_status == OrderStatus.CANCELLED.value:
        order.cancelled_at = now
        order.cancellation_reason = reason
        order.assignment_status = AssignmentStatus.CANCELLED.value
        # Cancel any pending offer and release reserved capacity
        pending_offers = db.execute(
            select(RiderOffer).where(RiderOffer.order_id == order.id, RiderOffer.status == OfferStatus.PENDING.value)
        ).scalars().all()
        for offer in pending_offers:
            offer.status = OfferStatus.CANCELLED.value
            offer.responded_at = now
            if not offer.capacity_released:
                offer.capacity_released = True
                db.execute(
                    update(Rider)
                    .where(Rider.id == offer.rider_id, Rider.reserved_count > 0)
                    .values(reserved_count=Rider.reserved_count - 1, updated_at=now)
                    .execution_options(synchronize_session=False)
                )
        # Release active assignment if order was assigned before pickup
        assignment = db.execute(
            select(OrderAssignment).where(OrderAssignment.order_id == order.id, OrderAssignment.is_active.is_(True))
        ).scalar_one_or_none()
        if assignment:
            assignment.is_active = False
            assignment.completed_at = now
            db.execute(
                update(Rider)
                .where(Rider.id == assignment.rider_id, Rider.active_count > 0)
                .values(active_count=Rider.active_count - 1, updated_at=now)
                .execution_options(synchronize_session=False)
            )

    prev_status = order.status
    order.status = target_status
    order.updated_at = now

    record_order_event(
        db,
        order_id=order.id,
        event_type=f"ORDER_{target_status}",
        actor_id=actor_id,
        actor_role=actor_role,
        payload={
            "from": prev_status,
            "to": target_status,
            "reason": reason,
            "assignment_status": order.assignment_status,
        },
    )

    db.commit()
    db.refresh(order)

    publish_live_order_update(
        order.id,
        "status_updated",
        {
            "status": order.status,
            "previous_status": prev_status,
            "assignment_status": order.assignment_status,
            "assigned_rider_id": order.assigned_rider_id,
        },
    )
    return order, True
