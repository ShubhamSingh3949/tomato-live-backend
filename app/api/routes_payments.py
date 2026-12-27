import json
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, Request
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import get_db, is_postgres
from app.core.exceptions import AppError, NotFoundError, UnauthorizedError
from app.core.security import verify_webhook_signature
from app.core.utils import utcnow
from app.models.entities import Order, PaymentEvent, PaymentStatus
from app.schemas.api import PaymentWebhookPayload
from app.services.events import publish_live_order_update, record_order_event

router = APIRouter(prefix="/api/payments", tags=["Payments"])


@router.post("/webhook")
async def payment_webhook(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    db: Session = Depends(get_db),
):
    raw_body = await request.body()

    if not x_signature:
        raise UnauthorizedError("Missing X-Signature header", code="INVALID_SIGNATURE")

    is_valid, sig_ts, reason = verify_webhook_signature(raw_body=raw_body, header_value=x_signature)
    if not is_valid:
        raise UnauthorizedError(f"Webhook signature verification failed: {reason}", code="INVALID_SIGNATURE")

    try:
        parsed_json = json.loads(raw_body.decode("utf-8"))
        payload = PaymentWebhookPayload.model_validate(parsed_json)
    except (UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
        raise AppError(f"Invalid webhook payload: {exc}", status_code=400, code="INVALID_PAYLOAD")

    # Idempotency check before insert
    existing = db.execute(select(PaymentEvent).where(PaymentEvent.event_id == payload.id)).scalar_one_or_none()
    if existing:
        existing_order = db.get(Order, existing.order_id)
        return {
            "status": "duplicate_ignored",
            "event_id": payload.id,
            "order_id": existing.order_id,
            "event_type": existing.event_type,
            "payment_status": existing_order.payment_status if existing_order else None,
        }

    order_stmt = select(Order).where(Order.id == payload.data.order_id)
    if is_postgres(db):
        order_stmt = order_stmt.with_for_update()
    order = db.execute(order_stmt).scalar_one_or_none()
    if order is None:
        raise NotFoundError(f"Order {payload.data.order_id} not found")

    event_row = PaymentEvent(
        event_id=payload.id,
        order_id=order.id,
        event_type=payload.type,
        amount=Decimal(str(payload.data.amount)).quantize(Decimal("0.01")),
        signature_timestamp=sig_ts,
        raw_payload=parsed_json,
        processed_at=utcnow(),
    )
    db.add(event_row)

    new_payment_status = order.payment_status
    if payload.type == "payment.succeeded":
        if order.payment_status != PaymentStatus.SUCCEEDED.value:
            order.payment_status = PaymentStatus.SUCCEEDED.value
            order.updated_at = utcnow()
            new_payment_status = PaymentStatus.SUCCEEDED.value
            record_order_event(
                db,
                order_id=order.id,
                event_type="PAYMENT_SUCCEEDED",
                payload={"event_id": payload.id, "amount": float(payload.data.amount)},
            )
    elif payload.type == "payment.failed":
        if order.payment_status == PaymentStatus.PENDING.value:
            order.payment_status = PaymentStatus.FAILED.value
            order.updated_at = utcnow()
            new_payment_status = PaymentStatus.FAILED.value
            record_order_event(
                db,
                order_id=order.id,
                event_type="PAYMENT_FAILED",
                payload={"event_id": payload.id, "amount": float(payload.data.amount)},
            )

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return {
            "status": "duplicate_ignored",
            "event_id": payload.id,
            "order_id": order.id,
        }

    publish_live_order_update(
        order.id,
        "payment_updated",
        {"event_id": payload.id, "event_type": payload.type, "payment_status": new_payment_status},
    )

    return {
        "status": "processed",
        "event_id": payload.id,
        "order_id": order.id,
        "payment_status": new_payment_status,
    }
