from datetime import timedelta
from typing import Any

from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.database import get_session_factory, is_postgres
from app.core.logging import get_logger
from app.core.redis_client import redis_manager
from app.core.utils import utcnow
from app.models.entities import OutboxEvent, OutboxStatus
from app.services.dispatch import dispatch_order, expire_stale_offers

logger = get_logger(__name__)


def process_dispatch_job(order_id: str, outbox_id: str | None = None) -> dict[str, Any]:
    """RQ worker task: execute concurrency-safe dispatch for one READY order."""
    session = get_session_factory()()
    try:
        result = dispatch_order(session, order_id)
        if outbox_id:
            session.execute(
                update(OutboxEvent)
                .where(OutboxEvent.id == outbox_id)
                .values(status=OutboxStatus.PROCESSED.value, processed_at=utcnow(), last_error=None)
                .execution_options(synchronize_session=False)
            )
            session.commit()
        logger.info("Dispatch job completed", extra={"order_id": order_id, "job_id": outbox_id})
        return result
    except Exception as exc:
        session.rollback()
        logger.exception("Dispatch job failed: %s", exc, extra={"order_id": order_id, "job_id": outbox_id})
        if outbox_id:
            _mark_outbox_retry(session, outbox_id, str(exc))
        raise
    finally:
        session.close()


def _mark_outbox_retry(session, outbox_id: str, error_msg: str) -> None:
    settings = get_settings()
    row = session.get(OutboxEvent, outbox_id)
    if row is None:
        return
    attempts = row.attempts + 1
    if attempts >= settings.outbox_max_attempts:
        row.status = OutboxStatus.FAILED.value
    else:
        row.status = OutboxStatus.PENDING.value
        backoff_sec = min(60, 2 ** min(attempts, 6))
        row.next_retry_at = utcnow() + timedelta(seconds=backoff_sec)
    row.attempts = attempts
    row.last_error = error_msg[:1000]
    session.commit()


def relay_outbox_events(use_rq: bool = True, batch_size: int | None = None) -> int:
    """Poll PENDING outbox events and publish dispatch jobs to Redis/RQ.

    Returns the number of events dispatched/published in this cycle.
    """
    settings = get_settings()
    limit = batch_size or settings.outbox_batch_size
    session = get_session_factory()()
    published = 0

    try:
        now = utcnow()
        stmt = (
            select(OutboxEvent)
            .where(
                OutboxEvent.status == OutboxStatus.PENDING.value,
                OutboxEvent.next_retry_at <= now,
            )
            .order_by(OutboxEvent.created_at.asc())
            .limit(limit)
        )
        if is_postgres(session):
            stmt = stmt.with_for_update(skip_locked=True)

        rows = session.execute(stmt).scalars().all()
        if not rows:
            return 0

        claimed: list[tuple[str, str]] = []
        for row in rows:
            if row.event_type != "DISPATCH_ORDER":
                session.execute(
                    update(OutboxEvent)
                    .where(OutboxEvent.id == row.id, OutboxEvent.status == OutboxStatus.PENDING.value)
                    .values(status=OutboxStatus.PROCESSED.value, processed_at=now)
                    .execution_options(synchronize_session=False)
                )
                published += 1
                continue

            order_id = (row.payload or {}).get("order_id") or row.aggregate_id
            # Claim all rows inside the single locked transaction before committing
            claim = session.execute(
                update(OutboxEvent)
                .where(OutboxEvent.id == row.id, OutboxEvent.status == OutboxStatus.PENDING.value)
                .values(status=OutboxStatus.PUBLISHED.value, attempts=row.attempts + 1)
                .execution_options(synchronize_session=False)
            )
            if claim.rowcount == 1:
                claimed.append((row.id, order_id))

        # Single commit releases all row locks cleanly before talking to Redis/RQ
        session.commit()

        for outbox_id, order_id in claimed:
            try:
                if use_rq:
                    queue = redis_manager.get_queue()
                    queue.enqueue(
                        process_dispatch_job,
                        order_id,
                        outbox_id,
                        job_timeout=60,
                    )
                else:
                    process_dispatch_job(order_id, outbox_id)
                published += 1
            except Exception as exc:
                logger.warning("Failed to enqueue outbox event %s: %s", outbox_id, exc)
                _mark_outbox_retry(session, outbox_id, str(exc))

        return published
    finally:
        session.close()


def run_reaper_cycle() -> int:
    """Expire overdue rider offers and release capacity / trigger reassignment."""
    session = get_session_factory()()
    try:
        return expire_stale_offers(session)
    finally:
        session.close()
