import json
import time
from typing import Any

import redis
from rq import Queue

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

RIDERS_GEO_KEY = "riders:geo"
WORKER_HEARTBEAT_KEY = "worker:heartbeat"


class RedisManager:
    def __init__(self) -> None:
        self._client: redis.Redis | None = None
        self._raw_client: redis.Redis | None = None
        self._override: redis.Redis | None = None

    def set_client(self, client: redis.Redis | None) -> None:
        """Override Redis client (used by tests with FakeRedis)."""
        self._override = client

    def get_client(self) -> redis.Redis:
        if self._override is not None:
            return self._override
        if self._client is None:
            settings = get_settings()
            self._client = redis.Redis.from_url(
                settings.effective_redis_url,
                decode_responses=True,
                socket_connect_timeout=3,
                socket_timeout=5,
                health_check_interval=30,
            )
        return self._client

    def ping(self) -> bool:
        try:
            return bool(self.get_client().ping())
        except Exception as exc:
            logger.warning("Redis ping failed: %s", exc)
            return False

    def get_queue(self, name: str | None = None) -> Queue:
        settings = get_settings()
        qname = name or settings.rq_queue_name
        # RQ expects bytes-friendly connection for binary payloads; cache a single raw client.
        if self._override is not None:
            return Queue(qname, connection=self._override, is_async=False)
        if self._raw_client is None:
            self._raw_client = redis.Redis.from_url(
                settings.effective_redis_url,
                decode_responses=False,
                socket_connect_timeout=3,
                socket_timeout=5,
                health_check_interval=30,
            )
        return Queue(qname, connection=self._raw_client)

    def check_rate_limit(self, key: str, limit: int, window_seconds: int = 60) -> bool | None:
        """Distributed sliding-window rate limiter backed by Redis ZSET.

        Returns True (allowed), False (limit exceeded), or None if Redis is unavailable
        so callers can fall back gracefully to local limiting.
        """
        try:
            client = self.get_client()
            now_ms = int(time.time() * 1000)
            window_start = now_ms - (window_seconds * 1000)
            redis_key = f"rl:{key}"
            member = f"{now_ms}-{time.perf_counter_ns()}"
            pipe = client.pipeline(transaction=True)
            pipe.zremrangebyscore(redis_key, 0, window_start)
            pipe.zadd(redis_key, {member: now_ms})
            pipe.zcard(redis_key)
            pipe.expire(redis_key, window_seconds + 5)
            results = pipe.execute()
            count = int(results[2])
            return count <= limit
        except Exception as exc:
            logger.debug("Redis rate limit fallback triggered: %s", exc)
            return None

    # --- Rider GEO & Location Cache ---
    def update_rider_location(
        self,
        rider_id: str,
        lat: float,
        lng: float,
        timestamp_iso: str,
        is_available: bool,
        ttl_seconds: int | None = None,
    ) -> None:
        settings = get_settings()
        ttl = ttl_seconds or settings.rider_offline_after_seconds
        try:
            client = self.get_client()
            pipe = client.pipeline(transaction=True)
            if is_available:
                pipe.geoadd(RIDERS_GEO_KEY, (lng, lat, rider_id))
            else:
                pipe.zrem(RIDERS_GEO_KEY, rider_id)
            loc_key = f"rider:{rider_id}:loc"
            pipe.hset(
                loc_key,
                mapping={
                    "lat": str(lat),
                    "lng": str(lng),
                    "updated_at": timestamp_iso,
                    "is_available": "1" if is_available else "0",
                },
            )
            pipe.expire(loc_key, ttl)
            pipe.execute()
        except Exception as exc:
            logger.warning("Failed to update rider location in Redis: %s", exc, extra={"rider_id": rider_id})

    def remove_rider_from_geo(self, rider_id: str) -> None:
        try:
            client = self.get_client()
            client.zrem(RIDERS_GEO_KEY, rider_id)
            client.delete(f"rider:{rider_id}:loc")
        except Exception as exc:
            logger.warning("Failed to remove rider from Redis GEO: %s", exc, extra={"rider_id": rider_id})

    def find_nearby_riders(self, lat: float, lng: float, radius_km: float, count: int = 50) -> list[tuple[str, float]]:
        """Query Redis GEO index for riders within radius_km, sorted nearest-first.

        Returns list of (rider_id, distance_km).
        """
        try:
            client = self.get_client()
            results = client.geosearch(
                RIDERS_GEO_KEY,
                longitude=lng,
                latitude=lat,
                radius=radius_km,
                unit="km",
                sort="ASC",
                withdist=True,
                count=count,
            )
            out: list[tuple[str, float]] = []
            for item in results:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    rider_id = item[0].decode() if isinstance(item[0], bytes) else str(item[0])
                    dist = float(item[1])
                    # Only include if location TTL key is still alive (60s freshness guard)
                    if client.exists(f"rider:{rider_id}:loc"):
                        out.append((rider_id, dist))
            return out
        except Exception as exc:
            logger.warning("Redis GEO search failed, falling back to DB: %s", exc)
            return []

    def get_rider_location(self, rider_id: str) -> dict[str, Any] | None:
        try:
            data = self.get_client().hgetall(f"rider:{rider_id}:loc")
            if not data:
                return None
            return {
                "lat": float(data["lat"]),
                "lng": float(data["lng"]),
                "updated_at": data.get("updated_at"),
                "is_available": data.get("is_available") == "1",
            }
        except Exception:
            return None

    # --- Live Tracking Pub/Sub ---
    def publish_order_event(self, order_id: str, event: dict[str, Any]) -> None:
        channel = f"order:{order_id}:events"
        try:
            self.get_client().publish(channel, json.dumps(event, default=str))
        except Exception as exc:
            logger.warning("Failed to publish order event to Redis: %s", exc, extra={"order_id": order_id})

    # --- Worker Heartbeat ---
    def set_worker_heartbeat(self, worker_id: str, meta: dict[str, Any] | None = None) -> None:
        settings = get_settings()
        payload = {"worker_id": worker_id, "ts": time.time(), **(meta or {})}
        try:
            self.get_client().set(
                f"{WORKER_HEARTBEAT_KEY}:{worker_id}",
                json.dumps(payload),
                ex=settings.worker_heartbeat_ttl_seconds,
            )
            self.get_client().set(
                WORKER_HEARTBEAT_KEY,
                json.dumps(payload),
                ex=settings.worker_heartbeat_ttl_seconds,
            )
        except Exception as exc:
            logger.warning("Failed to update worker heartbeat: %s", exc)

    def get_worker_heartbeat(self) -> dict[str, Any] | None:
        try:
            raw = self.get_client().get(WORKER_HEARTBEAT_KEY)
            return json.loads(raw) if raw else None
        except Exception:
            return None

    def get_queue_depth(self, name: str | None = None) -> int | None:
        try:
            settings = get_settings()
            qname = name or settings.rq_queue_name
            return int(self.get_client().llen(f"rq:queue:{qname}"))
        except Exception:
            return None


redis_manager = RedisManager()
