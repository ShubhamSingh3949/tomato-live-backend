import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import (
    routes_auth,
    routes_eval,
    routes_health,
    routes_orders,
    routes_payments,
    routes_restaurants,
    routes_riders,
    routes_support,
)
from app.core.config import get_settings
from app.core.database import Base, get_engine
from app.core.exceptions import AppError
from app.core.logging import configure_logging, get_logger
from app.core.redis_client import redis_manager
import app.models  # noqa: F401

logger = get_logger(__name__)


class SlidingWindowRateLimiter:
    """Lightweight in-memory per-IP rate limiter (defense-in-depth alongside edge limits)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, limit: int, window_seconds: float = 60.0) -> bool:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            dq = self._buckets[key]
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= limit:
                return False
            dq.append(now)
            return True


rate_limiter = SlidingWindowRateLimiter()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    if settings.environment == "production" and settings.jwt_secret.startswith("dev-only-"):
        logger.critical("SECURITY WARNING: Default development JWT_SECRET is active in production!")
    if settings.auto_create_tables:
        Base.metadata.create_all(bind=get_engine())
    logger.info("Tomato Live API started", extra={"environment": settings.environment})
    yield
    logger.info("Tomato Live API shutting down")


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Tomato Live API",
        version=settings.app_version,
        description=(
            "Scalable food-order dispatch and real-time tracking backend designed for 50,000 orders/day. "
            "Features transactional order state machine, HMAC-SHA256 payment webhook verification, "
            "Redis GEO rider indexing, outbox-backed async RQ dispatch with 30s offer expiration & reassignment, "
            "atomic capacity enforcement, SSE live tracking with documented Haversine ETA model, and "
            "evidence-grounded AI support."
        ),
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def request_context_and_rate_limit(request: Request, call_next):
        req_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
        start = time.perf_counter()

        if settings.rate_limit_enabled and request.url.path not in ("/health", "/docs", "/openapi.json", "/redoc"):
            forwarded_for = request.headers.get("X-Forwarded-For", "")
            client_ip = forwarded_for.split(",")[0].strip() if forwarded_for else (request.client.host if request.client else "unknown")
            if "/location" in request.url.path:
                rl_key, rl_limit = f"loc:{client_ip}", settings.rate_limit_location_per_minute
            else:
                rl_key, rl_limit = f"api:{client_ip}", settings.rate_limit_default_per_minute
            # Prefer Redis distributed rate limiting; fall back to local sliding window if Redis is unavailable
            allowed = redis_manager.check_rate_limit(rl_key, rl_limit, 60)
            if allowed is None:
                allowed = rate_limiter.allow(rl_key, rl_limit)
            if not allowed:
                return JSONResponse(
                    status_code=429,
                    content={
                        "error": {
                            "code": "RATE_LIMITED",
                            "message": "Too many requests; please retry shortly.",
                            "request_id": req_id,
                        }
                    },
                )

        response = await call_next(request)
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        response.headers["X-Request-ID"] = req_id
        logger.info(
            "http_request",
            extra={
                "request_id": req_id,
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": duration_ms,
            },
        )
        return response

    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                    "path": request.url.path,
                }
            },
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Request validation failed",
                    "details": {"errors": exc.errors()},
                    "path": request.url.path,
                }
            },
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception):
        logger.exception("Unhandled server exception: %s", exc)
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "An unexpected internal error occurred.",
                    "path": request.url.path,
                }
            },
        )

    @app.get("/", tags=["Root"])
    def root():
        return {
            "service": settings.app_name,
            "version": settings.app_version,
            "docs": "/docs",
            "health": "/health",
        }

    app.include_router(routes_health.router)
    app.include_router(routes_auth.router)
    app.include_router(routes_restaurants.router)
    app.include_router(routes_riders.router)
    app.include_router(routes_orders.router)
    app.include_router(routes_payments.router)
    app.include_router(routes_support.router)
    app.include_router(routes_eval.router)

    return app


app = create_app()
