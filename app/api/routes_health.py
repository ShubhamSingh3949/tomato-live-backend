import os

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.redis_client import redis_manager
from app.models.entities import OutboxEvent, OutboxStatus

router = APIRouter(tags=["Health"])


@router.get("/health")
def health_check(db: Session = Depends(get_db)):
    settings = get_settings()

    db_ok = False
    db_error = None
    outbox_pending = None
    try:
        db.execute(text("SELECT 1"))
        db_ok = True
        outbox_pending = int(
            db.execute(
                select(func.count(OutboxEvent.id)).where(OutboxEvent.status == OutboxStatus.PENDING.value)
            ).scalar_one()
        )
    except Exception as exc:
        db_error = str(exc)

    redis_ok = redis_manager.ping()
    worker_hb = redis_manager.get_worker_heartbeat() if redis_ok else None
    queue_depth = redis_manager.get_queue_depth() if redis_ok else None

    overall_status = "ok" if (db_ok and redis_ok) else "degraded"
    http_code = 200 if db_ok else 503

    payload = {
        "status": overall_status,
        "service": settings.app_name,
        "version": settings.app_version,
        "environment": settings.environment,
        "runtime": "vercel" if settings.is_vercel else "standard",
        "region": os.getenv("VERCEL_REGION") or None,
        "eval_enabled": settings.eval_enabled,
        "checks": {
            "database": {"ok": db_ok, "error": db_error},
            "redis": {"ok": redis_ok, "queue_depth": queue_depth},
            "worker": {
                "ok": worker_hb is not None,
                "heartbeat": worker_hb,
            },
            "outbox_pending": outbox_pending,
        },
    }
    return JSONResponse(content=payload, status_code=http_code)
