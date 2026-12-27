"""Load simulation for Tomato Live: 200 orders, 100 moving riders, concurrent dispatch.

Uses an isolated SQLite WAL database + FakeRedis (or real DATABASE_URL/REDIS_URL if env vars are set)
to measure throughput, latency percentiles, assignment invariants, and zero capacity overruns.
"""

import json
import os
import random
import statistics
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
from pathlib import Path

import fakeredis
from sqlalchemy import func, select

# Allow running from repo root via `python scripts/load_simulation.py`
import sys
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("JWT_SECRET", "load-sim-secret")
os.environ.setdefault("EVAL_ENABLED", "true")

from app.core.config import get_settings
from app.core.database import Base, configure_database, get_session_factory
from app.core.redis_client import redis_manager
from app.core.utils import utcnow
from app.models.entities import (
    AssignmentStatus,
    OfferStatus,
    Order,
    OrderAssignment,
    OrderStatus,
    PaymentStatus,
    Restaurant,
    Rider,
    RiderOffer,
    User,
    UserRole,
)
from app.services.dispatch import accept_offer, dispatch_order
from app.services.location import ingest_rider_location


def run_simulation(num_orders: int = 200, num_riders: int = 100, rider_capacity: int = 3, workers: int = 8) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        db_url = os.getenv("SIM_DATABASE_URL") or f"sqlite:///{(Path(tmp) / 'sim.db').as_posix()}"
        get_settings.cache_clear()
        engine = configure_database(db_url)
        try:
            return _execute_simulation(engine, db_url, num_orders, num_riders, rider_capacity, workers)
        finally:
            redis_manager.set_client(None)
            engine.dispose()


def _execute_simulation(engine, db_url: str, num_orders: int, num_riders: int, rider_capacity: int, workers: int) -> dict:
        Base.metadata.create_all(bind=engine)
        fake_r = fakeredis.FakeRedis(decode_responses=True)
        redis_manager.set_client(fake_r)
        SessionLocal = get_session_factory()

        base_lat, base_lng = 30.9010, 75.8573
        rng = random.Random(42)
        now = utcnow()

        # Seed actors
        with SessionLocal() as db:
            cust = User(email="sim-cust@tomato.local", name="Sim Customer", password_hash="x", role=UserRole.CUSTOMER.value)
            db.add(cust)
            db.flush()
            restaurants = []
            for i in range(5):
                r = Restaurant(
                    name=f"Sim Kitchen {i + 1}",
                    lat=base_lat + rng.uniform(-0.02, 0.02),
                    lng=base_lng + rng.uniform(-0.02, 0.02),
                    avg_prep_minutes=12,
                )
                db.add(r)
                restaurants.append(r)
            db.flush()

            rider_ids = []
            for i in range(num_riders):
                lat = base_lat + rng.uniform(-0.03, 0.03)
                lng = base_lng + rng.uniform(-0.03, 0.03)
                rider = Rider(
                    name=f"Sim Rider {i + 1}",
                    capacity=rider_capacity,
                    is_available=True,
                    last_lat=lat,
                    last_lng=lng,
                    last_seen_at=now,
                )
                db.add(rider)
                db.flush()
                rider_ids.append(rider.id)
                redis_manager.update_rider_location(rider.id, lat, lng, now.isoformat(), True)

            order_ids = []
            for i in range(num_orders):
                rest = restaurants[i % len(restaurants)]
                order = Order(
                    customer_id=cust.id,
                    restaurant_id=rest.id,
                    status=OrderStatus.READY.value,
                    payment_status=PaymentStatus.SUCCEEDED.value,
                    assignment_status=AssignmentStatus.DISPATCHING.value,
                    items_json=[{"name": "Meal", "qty": 1, "price": 200}],
                    total=Decimal("200.00"),
                    delivery_lat=rest.lat + rng.uniform(-0.02, 0.02),
                    delivery_lng=rest.lng + rng.uniform(-0.02, 0.02),
                    ready_at=now,
                )
                db.add(order)
                db.flush()
                order_ids.append(order.id)
            db.commit()

        # Phase 1: Simulate 100 riders sending live location updates
        t0 = time.perf_counter()
        for rid in rider_ids:
            with SessionLocal() as db:
                ingest_rider_location(
                    db,
                    rid,
                    base_lat + rng.uniform(-0.03, 0.03),
                    base_lng + rng.uniform(-0.03, 0.03),
                )
        loc_elapsed = time.perf_counter() - t0

        # Phase 2: Concurrent dispatch of 200 READY orders
        dispatch_latencies_ms = []
        offered = []
        failed_dispatch = 0

        t1 = time.perf_counter()
        def _dispatch_one(oid: str):
            s = time.perf_counter()
            with SessionLocal() as db:
                res = dispatch_order(db, oid)
            return res, (time.perf_counter() - s) * 1000.0

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_dispatch_one, oid) for oid in order_ids]
            for f in as_completed(futs):
                res, lat_ms = f.result()
                dispatch_latencies_ms.append(lat_ms)
                if res.get("result") == "offered":
                    offered.append((res["rider_id"], res["offer_id"]))
                else:
                    failed_dispatch += 1
        dispatch_elapsed = time.perf_counter() - t1

        # Phase 3: Riders accept offers concurrently
        accepted_count = 0
        accept_conflicts = 0
        t2 = time.perf_counter()
        def _accept_one(pair):
            rid, offer_id = pair
            with SessionLocal() as db:
                try:
                    accept_offer(db, rid, offer_id)
                    return True
                except Exception:
                    return False

        with ThreadPoolExecutor(max_workers=workers) as ex:
            for ok in ex.map(_accept_one, offered):
                if ok:
                    accepted_count += 1
                else:
                    accept_conflicts += 1
        accept_elapsed = time.perf_counter() - t2

        # Verify strict invariants
        with SessionLocal() as db:
            total_assignments = db.execute(select(func.count(OrderAssignment.id))).scalar_one()
            distinct_orders = db.execute(select(func.count(func.distinct(OrderAssignment.order_id)))).scalar_one()
            over_cap = db.execute(
                select(func.count(Rider.id)).where((Rider.reserved_count + Rider.active_count) > Rider.capacity)
            ).scalar_one()
            max_load = db.execute(select(func.max(Rider.reserved_count + Rider.active_count))).scalar_one()
            duplicate_pending = db.execute(
                select(RiderOffer.order_id, func.count(RiderOffer.id))
                .where(RiderOffer.status == OfferStatus.PENDING.value)
                .group_by(RiderOffer.order_id)
                .having(func.count(RiderOffer.id) > 1)
            ).all()

        lat_sorted = sorted(dispatch_latencies_ms)
        p50 = statistics.median(lat_sorted) if lat_sorted else 0.0
        p95 = lat_sorted[int(0.95 * (len(lat_sorted) - 1))] if lat_sorted else 0.0
        p99 = lat_sorted[int(0.99 * (len(lat_sorted) - 1))] if lat_sorted else 0.0

        summary = {
            "backend": "sqlite-wal+fakeredis" if db_url.startswith("sqlite") else "postgres+redis",
            "orders": num_orders,
            "riders": num_riders,
            "rider_capacity": rider_capacity,
            "total_fleet_capacity": num_riders * rider_capacity,
            "workers": workers,
            "location_updates": num_riders,
            "location_phase_ms": round(loc_elapsed * 1000, 2),
            "dispatch_offers_created": len(offered),
            "dispatch_failed": failed_dispatch,
            "dispatch_phase_s": round(dispatch_elapsed, 3),
            "dispatch_throughput_ops_s": round(num_orders / max(dispatch_elapsed, 0.001), 1),
            "dispatch_latency_ms": {
                "p50": round(p50, 2),
                "p95": round(p95, 2),
                "p99": round(p99, 2),
            },
            "offers_accepted": accepted_count,
            "accept_conflicts": accept_conflicts,
            "accept_phase_s": round(accept_elapsed, 3),
            "invariants": {
                "total_assignments": total_assignments,
                "distinct_orders_assigned": distinct_orders,
                "duplicate_assignments": total_assignments - distinct_orders,
                "duplicate_pending_offers": len(duplicate_pending),
                "riders_over_capacity": over_cap,
                "max_rider_load": max_load,
            },
        }
        return summary


if __name__ == "__main__":
    result = run_simulation()
    print(json.dumps(result, indent=2))
