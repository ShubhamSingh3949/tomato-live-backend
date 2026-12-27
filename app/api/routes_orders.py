import asyncio
import json
import time
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import AuthContext, get_current_user
from app.core.config import get_settings
from app.core.database import get_db, get_session_factory
from app.core.exceptions import ForbiddenError, NotFoundError
from app.core.redis_client import redis_manager
from app.models.entities import AssignmentStatus, Order, OrderStatus, PaymentStatus, Restaurant, UserRole
from app.schemas.api import OrderCreateRequest, OrderOut, OrderStatusUpdateRequest
from app.services.eta import serialize_order
from app.services.events import publish_live_order_update, record_order_event
from app.services.order_state import transition_order_status

router = APIRouter(prefix="/api/orders", tags=["Orders & Live Tracking"])


def _can_view_order(ctx: AuthContext, order: Order) -> bool:
    if ctx.role == UserRole.ADMIN.value:
        return True
    if ctx.role == UserRole.CUSTOMER.value and order.customer_id == ctx.user_id:
        return True
    if ctx.role == UserRole.RESTAURANT.value and ctx.restaurant_id == order.restaurant_id:
        return True
    if ctx.role == UserRole.RIDER.value and ctx.rider_id == order.assigned_rider_id:
        return True
    return False


@router.get("", response_model=list[OrderOut])
def list_orders(
    ctx: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    stmt = select(Order).order_by(Order.created_at.desc()).limit(100)
    if ctx.role == UserRole.CUSTOMER.value:
        stmt = stmt.where(Order.customer_id == ctx.user_id)
    elif ctx.role == UserRole.RESTAURANT.value:
        stmt = stmt.where(Order.restaurant_id == ctx.restaurant_id)
    elif ctx.role == UserRole.RIDER.value:
        stmt = stmt.where(Order.assigned_rider_id == ctx.rider_id)
    orders = db.execute(stmt).scalars().all()
    return [serialize_order(db, o, include_events=False) for o in orders]


@router.post("", response_model=OrderOut, status_code=201)
def create_order(
    payload: OrderCreateRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if ctx.role not in (UserRole.CUSTOMER.value, UserRole.ADMIN.value):
        raise ForbiddenError("Only customers or admins can place orders")

    idem_key = idempotency_key.strip() if idempotency_key else None

    if idem_key:
        existing = db.execute(
            select(Order).where(Order.customer_id == ctx.user_id, Order.idempotency_key == idem_key)
        ).scalar_one_or_none()
        if existing:
            return serialize_order(db, existing)

    restaurant = db.get(Restaurant, payload.restaurant_id)
    if restaurant is None:
        raise NotFoundError(f"Restaurant {payload.restaurant_id} not found")

    computed_total = sum(Decimal(str(item.price)) * item.qty for item in payload.items)
    total = Decimal(str(payload.total)) if payload.total is not None else computed_total
    total = total.quantize(Decimal("0.01"))

    delivery_lat = payload.delivery_lat if payload.delivery_lat is not None else round(restaurant.lat + 0.01, 6)
    delivery_lng = payload.delivery_lng if payload.delivery_lng is not None else round(restaurant.lng + 0.01, 6)

    order = Order(
        customer_id=ctx.user_id,
        restaurant_id=restaurant.id,
        status=OrderStatus.PLACED.value,
        payment_status=PaymentStatus.PENDING.value,
        assignment_status=AssignmentStatus.UNASSIGNED.value,
        items_json=[i.model_dump() for i in payload.items],
        total=total,
        currency=payload.currency,
        delivery_lat=delivery_lat,
        delivery_lng=delivery_lng,
        delivery_address=payload.delivery_address,
        idempotency_key=idem_key,
    )
    db.add(order)
    db.flush()

    record_order_event(
        db,
        order_id=order.id,
        event_type="ORDER_PLACED",
        actor_id=ctx.user_id,
        actor_role=ctx.role,
        payload={"total": float(total), "restaurant_id": restaurant.id, "item_count": len(payload.items)},
    )

    try:
        db.commit()
        db.refresh(order)
    except IntegrityError:
        db.rollback()
        if idem_key:
            existing = db.execute(
                select(Order).where(Order.customer_id == ctx.user_id, Order.idempotency_key == idem_key)
            ).scalar_one_or_none()
            if existing:
                return serialize_order(db, existing)
        raise

    publish_live_order_update(
        order.id,
        "order_placed",
        {"status": order.status, "total": float(order.total), "payment_status": order.payment_status},
    )
    return serialize_order(db, order)


@router.get("/{order_id}", response_model=OrderOut)
def get_order(
    order_id: str,
    ctx: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    order = db.get(Order, order_id)
    if order is None:
        raise NotFoundError(f"Order {order_id} not found")
    if not _can_view_order(ctx, order):
        raise ForbiddenError("Not authorized to view this order")
    return serialize_order(db, order)


@router.post("/{order_id}/status", response_model=OrderOut)
def update_order_status(
    order_id: str,
    payload: OrderStatusUpdateRequest,
    ctx: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    order, _changed = transition_order_status(
        db=db,
        order_id=order_id,
        target_status=payload.status,
        actor_id=ctx.user_id,
        actor_role=ctx.role,
        actor_restaurant_id=ctx.restaurant_id,
        actor_rider_id=ctx.rider_id,
        reason=payload.reason,
    )
    return serialize_order(db, order)


@router.get("/{order_id}/track")
async def track_order_sse(
    order_id: str,
    request: Request,
    once: bool = False,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ctx: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Server-Sent Events (SSE) stream for real-time order status, rider location, and ETA updates.

    Includes `retry: 3000`, incrementing event IDs, `Last-Event-ID` reconnect support, heartbeat keep-alives,
    and graceful `event: timeout` closing before serverless function duration limits.
    Pass `?once=true` to receive the initial snapshot event and close immediately.
    """
    order = db.get(Order, order_id)
    if order is None:
        raise NotFoundError(f"Order {order_id} not found")
    if not _can_view_order(ctx, order):
        raise ForbiddenError("Not authorized to track this order")

    initial_snapshot = serialize_order(db, order, include_events=True).model_dump(mode="json")
    settings = get_settings()
    try:
        start_seq = int(last_event_id) + 1 if last_event_id and last_event_id.isdigit() else 1
    except Exception:
        start_seq = 1

    async def event_generator():
        seq = start_seq
        yield "retry: 3000\n\n"
        yield f"id: {seq}\nevent: snapshot\ndata: {json.dumps(initial_snapshot)}\n\n"
        seq += 1
        if once:
            return

        pubsub = None
        channel = f"order:{order_id}:events"
        try:
            client = redis_manager.get_client()
            pubsub = client.pubsub(ignore_subscribe_messages=True)
            pubsub.subscribe(channel)
        except Exception:
            pubsub = None

        start_time = time.monotonic()
        last_heartbeat = start_time
        last_state_sig = (
            initial_snapshot.get("status"),
            initial_snapshot.get("payment_status"),
            initial_snapshot.get("assignment_status"),
            initial_snapshot.get("assigned_rider_id"),
            (initial_snapshot.get("rider_location") or {}).get("updated_at"),
        )

        try:
            while True:
                if await request.is_disconnected():
                    break
                now_mono = time.monotonic()
                if (now_mono - start_time) >= settings.sse_max_duration_seconds:
                    yield f"id: {seq}\nevent: timeout\ndata: {json.dumps({'message': 'reconnect', 'retry_ms': 3000})}\n\n"
                    break

                emitted = False
                if pubsub is not None:
                    try:
                        msg = pubsub.get_message(timeout=0.05)
                        if msg and msg.get("type") == "message":
                            raw_data = msg.get("data")
                            if isinstance(raw_data, bytes):
                                raw_data = raw_data.decode("utf-8")
                            parsed = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
                            ev_name = parsed.get("event", "update")
                            yield f"id: {seq}\nevent: {ev_name}\ndata: {json.dumps(parsed)}\n\n"
                            seq += 1
                            emitted = True
                            ev_status = (parsed.get("data") or {}).get("status")
                            if ev_status in (OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value):
                                break
                    except Exception:
                        pubsub = None

                # DB fallback check guarantees updates even if Redis pubsub missed a frame
                if not emitted:
                    sess = get_session_factory()()
                    try:
                        fresh = sess.get(Order, order_id)
                        if fresh:
                            snap = serialize_order(sess, fresh, include_events=False).model_dump(mode="json")
                            sig = (
                                snap.get("status"),
                                snap.get("payment_status"),
                                snap.get("assignment_status"),
                                snap.get("assigned_rider_id"),
                                (snap.get("rider_location") or {}).get("updated_at"),
                            )
                            if sig != last_state_sig:
                                last_state_sig = sig
                                yield f"id: {seq}\nevent: update\ndata: {json.dumps(snap)}\n\n"
                                seq += 1
                                emitted = True
                            if fresh.status in (OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value):
                                yield f"id: {seq}\nevent: complete\ndata: {json.dumps(snap)}\n\n"
                                seq += 1
                                break
                    finally:
                        sess.close()

                if not emitted and (now_mono - last_heartbeat) >= settings.sse_heartbeat_seconds:
                    yield ": keep-alive\n\n"
                    last_heartbeat = now_mono

                await asyncio.sleep(settings.sse_poll_interval_seconds)
        finally:
            if pubsub is not None:
                try:
                    pubsub.unsubscribe(channel)
                    pubsub.close()
                except Exception:
                    pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
