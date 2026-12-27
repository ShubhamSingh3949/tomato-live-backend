from typing import Any

from sqlalchemy.orm import Session

from app.core.redis_client import redis_manager
from app.core.utils import utcnow
from app.models.entities import OrderEvent, OutboxEvent, OutboxStatus


def record_order_event(
    db: Session,
    order_id: str,
    event_type: str,
    payload: dict[str, Any] | None = None,
    actor_id: str | None = None,
    actor_role: str | None = None,
) -> OrderEvent:
    event = OrderEvent(
        order_id=order_id,
        event_type=event_type,
        actor_id=actor_id,
        actor_role=actor_role,
        payload=payload or {},
        created_at=utcnow(),
    )
    db.add(event)
    return event


def enqueue_outbox_event(
    db: Session,
    event_type: str,
    aggregate_id: str,
    payload: dict[str, Any] | None = None,
) -> OutboxEvent:
    """Persist an outbox record inside the SAME transaction as domain state changes."""
    now = utcnow()
    row = OutboxEvent(
        event_type=event_type,
        aggregate_id=aggregate_id,
        payload=payload or {},
        status=OutboxStatus.PENDING.value,
        attempts=0,
        next_retry_at=now,
        created_at=now,
    )
    db.add(row)
    return row


def publish_live_order_update(order_id: str, event_type: str, data: dict[str, Any]) -> None:
    """Best-effort publish to Redis Pub/Sub channel after DB commit."""
    redis_manager.publish_order_event(
        order_id,
        {
            "event": event_type,
            "order_id": order_id,
            "timestamp": utcnow().isoformat(),
            "data": data,
        },
    )
