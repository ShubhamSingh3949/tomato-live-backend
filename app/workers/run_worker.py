"""Background worker process for Tomato Live.

Runs three coordinated responsibilities with graceful SIGINT/SIGTERM shutdown:
1. Outbox relay loop (moves committed DISPATCH_ORDER outbox rows -> Redis/RQ queue)
2. Offer expiration reaper (expires PENDING offers after 30s, frees capacity, queues reassignment)
3. RQ worker consuming the `dispatch` queue (runs concurrency-safe rider selection)
"""

import os
import signal
import socket
import threading
import time
import uuid

from rq import SimpleWorker, Worker

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.core.redis_client import redis_manager
from app.workers.tasks import relay_outbox_events, run_reaper_cycle

logger = get_logger(__name__)
_stop_event = threading.Event()


def _handle_signal(signum, _frame) -> None:
    logger.info("Shutdown signal received (%s); stopping worker gracefully", signum)
    _stop_event.set()


def _maintenance_loop(worker_id: str) -> None:
    """Background daemon thread running outbox relay, offer expiration reaper, and Redis heartbeat."""
    settings = get_settings()
    interval = max(0.25, settings.worker_poll_interval_seconds)

    while not _stop_event.is_set():
        try:
            expired = run_reaper_cycle()
            relayed = relay_outbox_events(use_rq=True)
            redis_manager.set_worker_heartbeat(
                worker_id,
                {
                    "status": "running",
                    "last_expired": expired,
                    "last_relayed": relayed,
                    "queue": settings.rq_queue_name,
                },
            )
            if expired or relayed:
                logger.info(
                    "Maintenance cycle completed (expired=%d, relayed=%d)",
                    expired,
                    relayed,
                    extra={"worker_id": worker_id},
                )
        except Exception as exc:
            logger.exception("Error in worker maintenance loop: %s", exc, extra={"worker_id": worker_id})
        _stop_event.wait(interval)


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)

    worker_id = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    logger.info("Starting Tomato Live background worker", extra={"worker_id": worker_id})

    # Start maintenance thread (outbox relay + offer expiration + heartbeat)
    maint_thread = threading.Thread(target=_maintenance_loop, args=(worker_id,), daemon=True, name="tomato-maintenance")
    maint_thread.start()

    queue = redis_manager.get_queue()
    # SimpleWorker avoids os.fork issues on Windows & constrained small containers
    use_simple = os.name == "nt" or os.getenv("RQ_SIMPLE_WORKER", "true").lower() == "true"
    worker_cls = SimpleWorker if use_simple else Worker
    rq_worker = worker_cls([queue], connection=queue.connection, name=worker_id)

    try:
        while not _stop_event.is_set():
            rq_worker.work(burst=True, with_scheduler=False)
            _stop_event.wait(0.25)
    finally:
        _stop_event.set()
        maint_thread.join(timeout=5)
        logger.info("Tomato Live background worker stopped cleanly", extra={"worker_id": worker_id})


if __name__ == "__main__":
    main()
