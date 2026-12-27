import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from sqlalchemy import func, select

from app.core.security import compute_webhook_signature
from app.core.utils import utcnow
from app.models.entities import (
    AssignmentStatus,
    OfferStatus,
    Order,
    OrderAssignment,
    OrderEvent,
    OrderStatus,
    OutboxEvent,
    PaymentEvent,
    Rider,
    RiderOffer,
)
from app.services.dispatch import dispatch_order, expire_stale_offers
from app.workers.tasks import relay_outbox_events, run_reaper_cycle

WEBHOOK_SECRET = "whsec_aiopen_r2_test"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _signed_webhook(client, event_id: str, order_id: str, amount: float = 100.0, event_type: str = "payment.succeeded", ts: int | None = None, secret: str = WEBHOOK_SECRET):
    payload = {
        "id": event_id,
        "type": event_type,
        "data": {"order_id": order_id, "amount": amount},
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    t = ts if ts is not None else int(time.time())
    sig = compute_webhook_signature(secret, t, raw)
    headers = {
        "Content-Type": "application/json",
        "X-Signature": f"t={t},v1={sig}",
    }
    return client.post("/api/payments/webhook", content=raw, headers=headers)


def _bootstrap_eval(client, riders=3, restaurants=1, customers=1, capacity=2):
    resp = client.post(
        "/api/eval/actors",
        json={
            "riders": riders,
            "restaurants": restaurants,
            "customers": customers,
            "near": {"lat": 30.9010, "lng": 75.8573},
            "rider_capacity": capacity,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _create_ready_order(client, actors, amount=250.0, idem_key=None, event_id="evt_pay_1"):
    cust = actors["customers"][0]
    rest = actors["restaurants"][0]
    headers = _auth(cust["token"])
    if idem_key:
        headers["Idempotency-Key"] = idem_key

    order_resp = client.post(
        "/api/orders",
        json={
            "restaurant_id": rest["id"],
            "items": [{"name": "Butter Chicken Bowl", "qty": 1, "price": amount}],
            "delivery_lat": 30.9150,
            "delivery_lng": 75.8700,
        },
        headers=headers,
    )
    assert order_resp.status_code == 201, order_resp.text
    order = order_resp.json()

    pay_resp = _signed_webhook(client, event_id=event_id, order_id=order["id"], amount=amount)
    assert pay_resp.status_code == 200, pay_resp.text

    acc = client.post(f"/api/orders/{order['id']}/status", json={"status": "ACCEPTED"}, headers=_auth(rest["token"]))
    assert acc.status_code == 200, acc.text

    rdy = client.post(f"/api/orders/{order['id']}/status", json={"status": "READY"}, headers=_auth(rest["token"]))
    assert rdy.status_code == 200, rdy.text
    return rdy.json()


# 1. Health & Docs
def test_health_and_docs(client):
    h = client.get("/health")
    assert h.status_code == 200
    body = h.json()
    assert body["checks"]["database"]["ok"] is True
    assert body["checks"]["redis"]["ok"] is True

    d = client.get("/docs")
    assert d.status_code == 200


# 2. Customer authentication (register, login, /me)
def test_customer_authentication(client):
    reg = client.post(
        "/api/auth/register",
        json={"email": "alice@example.com", "name": "Alice", "password": "password123", "role": "customer"},
    )
    assert reg.status_code == 201
    token = reg.json()["access_token"]

    login = client.post("/api/auth/login", json={"email": "alice@example.com", "password": "password123"})
    assert login.status_code == 200
    assert login.json()["role"] == "customer"

    bad = client.post("/api/auth/login", json={"email": "alice@example.com", "password": "wrong"})
    assert bad.status_code == 401

    me = client.get("/api/auth/me", headers=_auth(token))
    assert me.status_code == 200
    assert me.json()["email"] == "alice@example.com"


# 3. Role-based authorization
def test_role_based_authorization(client):
    actors = _bootstrap_eval(client, riders=1, restaurants=1, customers=2)
    cust1, cust2 = actors["customers"][0], actors["customers"][1]
    rest = actors["restaurants"][0]
    rider = actors["riders"][0]

    # Unauthenticated rejected
    assert client.post("/api/orders", json={"restaurant_id": rest["id"], "items": [{"name": "A", "qty": 1, "price": 50}]}).status_code == 401

    # Rider cannot place order
    assert client.post(
        "/api/orders",
        json={"restaurant_id": rest["id"], "items": [{"name": "A", "qty": 1, "price": 50}]},
        headers=_auth(rider["token"]),
    ).status_code == 403

    order = client.post(
        "/api/orders",
        json={"restaurant_id": rest["id"], "items": [{"name": "Paneer Wrap", "qty": 1, "price": 120}]},
        headers=_auth(cust1["token"]),
    ).json()

    # Other customer cannot view order
    assert client.get(f"/api/orders/{order['id']}", headers=_auth(cust2["token"])).status_code == 403

    # Customer cannot accept order as restaurant
    assert client.post(f"/api/orders/{order['id']}/status", json={"status": "ACCEPTED"}, headers=_auth(cust1["token"])).status_code == 403


# 4. Order creation & 5. Idempotent order creation
def test_order_creation_and_idempotency(client, session_factory):
    actors = _bootstrap_eval(client, riders=1, restaurants=1, customers=1)
    cust = actors["customers"][0]
    rest = actors["restaurants"][0]

    payload = {
        "restaurant_id": rest["id"],
        "items": [{"name": "Biryani", "qty": 2, "price": 150.0}],
    }
    headers = {**_auth(cust["token"]), "Idempotency-Key": "idem-order-123"}

    r1 = client.post("/api/orders", json=payload, headers=headers)
    r2 = client.post("/api/orders", json=payload, headers=headers)

    assert r1.status_code == 201
    assert r2.status_code == 201
    assert r1.json()["id"] == r2.json()["id"]
    assert r1.json()["status"] == "PLACED"
    assert r1.json()["total"] == 300.0

    with session_factory() as db:
        count = db.execute(select(func.count(Order.id))).scalar_one()
        assert count == 1


# 6. Invalid order state transitions & payment gating
def test_invalid_order_state_transitions_and_payment_gate(client):
    actors = _bootstrap_eval(client, riders=1, restaurants=1, customers=1)
    cust = actors["customers"][0]
    rest = actors["restaurants"][0]

    order = client.post(
        "/api/orders",
        json={"restaurant_id": rest["id"], "items": [{"name": "Naan", "qty": 1, "price": 100}]},
        headers=_auth(cust["token"]),
    ).json()

    # Cannot accept before payment succeeds
    unpaid = client.post(f"/api/orders/{order['id']}/status", json={"status": "ACCEPTED"}, headers=_auth(rest["token"]))
    assert unpaid.status_code == 422
    assert unpaid.json()["error"]["code"] == "PAYMENT_REQUIRED"

    # Cannot jump PLACED -> READY
    skip = client.post(f"/api/orders/{order['id']}/status", json={"status": "READY"}, headers=_auth(rest["token"]))
    assert skip.status_code == 409

    # Pay and accept -> valid
    assert _signed_webhook(client, "evt_valid_1", order["id"], 100).status_code == 200
    acc = client.post(f"/api/orders/{order['id']}/status", json={"status": "ACCEPTED"}, headers=_auth(rest["token"]))
    assert acc.status_code == 200
    assert acc.json()["status"] == "ACCEPTED"

    # Duplicate ACCEPTED is idempotent (no duplicate events)
    acc2 = client.post(f"/api/orders/{order['id']}/status", json={"status": "ACCEPTED"}, headers=_auth(rest["token"]))
    assert acc2.status_code == 200
    assert len(acc2.json()["events"]) == len(acc.json()["events"])

    # Cannot go backwards ACCEPTED -> CANCELLED after DELIVERED
    rdy = client.post(f"/api/orders/{order['id']}/status", json={"status": "READY"}, headers=_auth(rest["token"]))
    assert rdy.status_code == 200


# 7. Payment webhook signature validation & 8. Duplicate payment events
def test_payment_webhook_security_and_idempotency(client, session_factory):
    actors = _bootstrap_eval(client, riders=1, restaurants=1, customers=1)
    cust = actors["customers"][0]
    rest = actors["restaurants"][0]
    order = client.post(
        "/api/orders",
        json={"restaurant_id": rest["id"], "items": [{"name": "Pasta", "qty": 1, "price": 200}]},
        headers=_auth(cust["token"]),
    ).json()

    # Missing signature
    raw = json.dumps({"id": "e0", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 200}}).encode()
    assert client.post("/api/payments/webhook", content=raw, headers={"Content-Type": "application/json"}).status_code == 401

    # Wrong secret
    assert _signed_webhook(client, "e1", order["id"], 200, secret="wrong_secret").status_code == 401

    # Stale timestamp (replay protection)
    assert _signed_webhook(client, "e2", order["id"], 200, ts=int(time.time()) - 999).status_code == 401

    # Valid signature
    ok1 = _signed_webhook(client, "evt_dup_test", order["id"], 200)
    assert ok1.status_code == 200
    assert ok1.json()["status"] == "processed"

    # Duplicate event_id ignored cleanly
    ok2 = _signed_webhook(client, "evt_dup_test", order["id"], 200)
    assert ok2.status_code == 200
    assert ok2.json()["status"] == "duplicate_ignored"

    with session_factory() as db:
        ev_count = db.execute(select(func.count(PaymentEvent.id)).where(PaymentEvent.event_id == "evt_dup_test")).scalar_one()
        assert ev_count == 1


# 9. Rider location updates & 10. Offline rider exclusion & 11. Nearest rider selection
def test_location_offline_exclusion_and_nearest_rider(client, session_factory):
    actors = _bootstrap_eval(client, riders=3, restaurants=1, customers=1, capacity=2)
    rest = actors["restaurants"][0]
    r_near, r_mid, r_far = actors["riders"][0], actors["riders"][1], actors["riders"][2]

    # Put r_near closest, r_mid slightly further, r_far far away
    assert client.post(f"/api/riders/{r_near['id']}/location", json={"lat": rest["lat"] + 0.0005, "lng": rest["lng"]}, headers=_auth(r_near["token"])).status_code == 200
    assert client.post(f"/api/riders/{r_mid['id']}/location", json={"lat": rest["lat"] + 0.005, "lng": rest["lng"]}, headers=_auth(r_mid["token"])).status_code == 200
    assert client.post(f"/api/riders/{r_far['id']}/location", json={"lat": rest["lat"] + 0.02, "lng": rest["lng"]}, headers=_auth(r_far["token"])).status_code == 200

    # Mark r_near offline (last ping > 60s ago) and expire Redis loc key
    with session_factory() as db:
        row = db.get(Rider, r_near["id"])
        row.last_seen_at = utcnow() - timedelta(seconds=120)
        db.commit()

    order = _create_ready_order(client, actors, event_id="evt_geo_1")
    # Dispatch runs in background worker via outbox -> never inside HTTP request!
    with session_factory() as db:
        assert db.get(Order, order["id"]).assignment_status == AssignmentStatus.DISPATCHING.value
        assert db.execute(select(func.count(OutboxEvent.id)).where(OutboxEvent.aggregate_id == order["id"])).scalar_one() == 1

    relay_outbox_events(use_rq=False)

    # Nearest ONLINE rider must be r_mid (r_near was excluded as offline!)
    offers_mid = client.get(f"/api/riders/{r_mid['id']}/offers", headers=_auth(r_mid["token"])).json()["offers"]
    assert len(offers_mid) == 1
    assert offers_mid[0]["order_id"] == order["id"]

    # Order restaurant status must STILL be READY (dispatch does not mutate prep state)
    assert client.get(f"/api/orders/{order['id']}", headers=_auth(rest["token"])).json()["status"] == "READY"


# 12. Rider capacity enforcement
def test_rider_capacity_enforcement(client, session_factory):
    actors = _bootstrap_eval(client, riders=1, restaurants=1, customers=1, capacity=1)
    rider = actors["riders"][0]

    o1 = _create_ready_order(client, actors, event_id="evt_cap_1")
    o2 = _create_ready_order(client, actors, event_id="evt_cap_2")

    relay_outbox_events(use_rq=False)

    offers = client.get(f"/api/riders/{rider['id']}/offers", headers=_auth(rider["token"])).json()["offers"]
    # Capacity is 1, so only 1 offer can be reserved for this rider!
    assert len(offers) == 1

    with session_factory() as db:
        r = db.get(Rider, rider["id"])
        assert r.reserved_count + r.active_count <= r.capacity
        assert r.reserved_count == 1
        statuses = {db.get(Order, o1["id"]).assignment_status, db.get(Order, o2["id"]).assignment_status}
        assert statuses == {AssignmentStatus.OFFERED.value, AssignmentStatus.NO_RIDER_AVAILABLE.value}


# 13. Simultaneous rider acceptance (no double accept)
def test_simultaneous_offer_acceptance(client, session_factory):
    actors = _bootstrap_eval(client, riders=2, restaurants=1, customers=1, capacity=2)
    rider = actors["riders"][0]
    order = _create_ready_order(client, actors, event_id="evt_sim_1")

    relay_outbox_events(use_rq=False)
    offers = client.get(f"/api/riders/{rider['id']}/offers", headers=_auth(rider["token"])).json()["offers"]
    offer_id = offers[0]["offer_id"]

    # Fire 5 simultaneous accept requests
    def _try_accept(_):
        return client.post(
            f"/api/riders/{rider['id']}/offers/{offer_id}/accept",
            headers=_auth(rider["token"]),
        ).status_code

    with ThreadPoolExecutor(max_workers=5) as ex:
        codes = list(ex.map(_try_accept, range(5)))

    assert codes.count(200) == 1
    assert all(c == 409 for c in codes if c != 200)

    with session_factory() as db:
        assignments = db.execute(select(OrderAssignment).where(OrderAssignment.order_id == order["id"])).scalars().all()
        assert len(assignments) == 1
        r = db.get(Rider, rider["id"])
        assert r.active_count == 1
        assert r.reserved_count == 0


# 14. Offer expiration, 15. Late acceptance rejection, 16. Automatic reassignment
def test_offer_expiration_late_accept_and_reassignment(client, session_factory):
    actors = _bootstrap_eval(client, riders=2, restaurants=1, customers=1, capacity=1)
    r1, r2 = actors["riders"][0], actors["riders"][1]
    order = _create_ready_order(client, actors, event_id="evt_exp_1")

    relay_outbox_events(use_rq=False)
    offer1_id = client.get(f"/api/riders/{r1['id']}/offers", headers=_auth(r1["token"])).json()["offers"][0]["offer_id"]

    # Fast-forward offer1 expiration past now
    with session_factory() as db:
        off = db.get(RiderOffer, offer1_id)
        off.expires_at = utcnow() - timedelta(seconds=5)
        db.commit()

    # Late acceptance must be rejected with 409 OFFER_EXPIRED
    late = client.post(f"/api/riders/{r1['id']}/offers/{offer1_id}/accept", headers=_auth(r1["token"]))
    assert late.status_code == 409
    assert late.json()["error"]["code"] == "OFFER_EXPIRED"

    # r1's reserved capacity must have been released!
    with session_factory() as db:
        assert db.get(Rider, r1["id"]).reserved_count == 0

    # Reaper + outbox relay reassigns to r2
    run_reaper_cycle()
    relay_outbox_events(use_rq=False)

    offers_r2 = client.get(f"/api/riders/{r2['id']}/offers", headers=_auth(r2["token"])).json()["offers"]
    assert len(offers_r2) == 1
    assert offers_r2[0]["order_id"] == order["id"]


# 17. Concurrent dispatch workers cannot assign same order twice or exceed capacity
def test_concurrent_dispatch_workers_no_duplicates(client, session_factory):
    actors = _bootstrap_eval(client, riders=3, restaurants=1, customers=1, capacity=1)
    order = _create_ready_order(client, actors, event_id="evt_conc_1")

    def _run_worker(_):
        with session_factory() as db:
            return dispatch_order(db, order["id"])

    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(_run_worker, range(6)))

    with session_factory() as db:
        pending_offers = db.execute(
            select(RiderOffer).where(RiderOffer.order_id == order["id"], RiderOffer.status == OfferStatus.PENDING.value)
        ).scalars().all()
        # Partial unique index + locking guarantee strictly ONE pending offer
        assert len(pending_offers) == 1

        total_reserved = db.execute(select(func.sum(Rider.reserved_count))).scalar_one()
        assert total_reserved == 1


# 18. Live tracking SSE endpoint
def test_live_tracking_sse_snapshot(client, session_factory):
    actors = _bootstrap_eval(client, riders=1, restaurants=1, customers=1)
    cust = actors["customers"][0]
    order = _create_ready_order(client, actors, event_id="evt_sse_1")
    relay_outbox_events(use_rq=False)

    resp = client.get(f"/api/orders/{order['id']}/track?once=true", headers=_auth(cust["token"]))
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]
    assert "event: snapshot" in resp.text
    assert order["id"] in resp.text


# 19. AI Support grounded answers
def test_support_grounded_answers(client, session_factory):
    actors = _bootstrap_eval(client, riders=1, restaurants=1, customers=1)
    cust = actors["customers"][0]
    rider = actors["riders"][0]

    # Missing order -> honest unavailable response
    missing = client.post(
        "/api/support/ask",
        json={"order_id": "nonexistent-id", "question": "Where is my order?"},
        headers=_auth(cust["token"]),
    )
    assert missing.status_code == 200
    assert missing.json()["delay_classification"] == "UNAVAILABLE"
    assert missing.json()["grounded"] is True

    # Real order with rider assigned & location ping
    order = _create_ready_order(client, actors, event_id="evt_sup_1")
    relay_outbox_events(use_rq=False)
    offer_id = client.get(f"/api/riders/{rider['id']}/offers", headers=_auth(rider["token"])).json()["offers"][0]["offer_id"]
    client.post(f"/api/riders/{rider['id']}/offers/{offer_id}/accept", headers=_auth(rider["token"]))
    client.post(f"/api/riders/{rider['id']}/location", json={"lat": 30.9055, "lng": 75.8611}, headers=_auth(rider["token"]))

    ask = client.post(
        "/api/support/ask",
        json={"order_id": order["id"], "question": "Where is my rider?"},
        headers=_auth(cust["token"]),
    )
    assert ask.status_code == 200
    data = ask.json()
    assert rider["id"] in data["answer"]
    assert "30.90550" in data["answer"]
    assert data["evidence"]["rider_online"] is True
    assert data["evidence"]["eta"]["minutes"] is not None

    # Simulate restaurant delay / rider assignment delay
    with session_factory() as db:
        o = db.get(Order, order["id"])
        o.assigned_rider_id = None
        o.assignment_status = AssignmentStatus.NO_RIDER_AVAILABLE.value
        db.commit()

    ask_delay = client.post(
        "/api/support/ask",
        json={"order_id": order["id"], "question": "Why is my order late?"},
        headers=_auth(cust["token"]),
    )
    assert ask_delay.status_code == 200
    assert ask_delay.json()["delay_classification"] == "RIDER_ASSIGNMENT_DELAY"


# 20. Full lifecycle + reject/reassign + capacity release on DELIVERED
def test_full_lifecycle_reject_reassign_and_delivery_release(client, session_factory):
    actors = _bootstrap_eval(client, riders=2, restaurants=1, customers=1, capacity=1)
    r1, r2 = actors["riders"][0], actors["riders"][1]
    order = _create_ready_order(client, actors, event_id="evt_full_1")

    relay_outbox_events(use_rq=False)
    off1_id = client.get(f"/api/riders/{r1['id']}/offers", headers=_auth(r1["token"])).json()["offers"][0]["offer_id"]

    # r1 rejects -> capacity freed immediately and reassignment queued
    rej = client.post(f"/api/riders/{r1['id']}/offers/{off1_id}/reject", headers=_auth(r1["token"]))
    assert rej.status_code == 200
    assert rej.json()["offer_status"] == "REJECTED"
    with session_factory() as db:
        assert db.get(Rider, r1["id"]).reserved_count == 0

    relay_outbox_events(use_rq=False)
    off2_id = client.get(f"/api/riders/{r2['id']}/offers", headers=_auth(r2["token"])).json()["offers"][0]["offer_id"]
    acc = client.post(f"/api/riders/{r2['id']}/offers/{off2_id}/accept", headers=_auth(r2["token"]))
    assert acc.status_code == 200
    assert acc.json()["order_status"] == "READY"  # Restaurant status unchanged!

    # Pickup & deliver as assigned rider
    p = client.post(f"/api/orders/{order['id']}/status", json={"status": "PICKED_UP"}, headers=_auth(r2["token"]))
    assert p.status_code == 200
    d = client.post(f"/api/orders/{order['id']}/status", json={"status": "DELIVERED"}, headers=_auth(r2["token"]))
    assert d.status_code == 200

    with session_factory() as db:
        rider2 = db.get(Rider, r2["id"])
        assert rider2.active_count == 0
        assert rider2.reserved_count == 0


# 21. PostgreSQL dialect SQL compilation verification (locking, constraints, partial index)
def test_postgres_dialect_sql_compilation():
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable

    from app.models.entities import OrderAssignment, OutboxEvent, Rider, RiderOffer

    pg = postgresql.dialect()
    skip_locked_sql = str(
        select(OutboxEvent)
        .where(OutboxEvent.status == "PENDING")
        .with_for_update(skip_locked=True)
        .compile(dialect=pg)
    )
    assert "FOR UPDATE SKIP LOCKED" in skip_locked_sql

    rider_ddl = str(CreateTable(Rider.__table__).compile(dialect=pg))
    assert "ck_rider_capacity_limit" in rider_ddl
    assert "reserved_count + active_count <= capacity" in rider_ddl

    assign_ddl = str(CreateTable(OrderAssignment.__table__).compile(dialect=pg))
    assert "UNIQUE (order_id)" in assign_ddl

    partial_idx = next(i for i in RiderOffer.__table__.indexes if i.name == "uq_one_pending_offer_per_order")
    idx_ddl = str(CreateIndex(partial_idx).compile(dialect=pg))
    assert "UNIQUE INDEX" in idx_ddl
    assert "WHERE status = 'PENDING'" in idx_ddl


# 22. Eval endpoint respects EVAL_ENABLED=false flag
def test_eval_endpoint_respects_flag(client, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setenv("EVAL_ENABLED", "false")
    get_settings.cache_clear()
    try:
        resp = client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 30.9, "lng": 75.85}},
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "EVAL_DISABLED"
    finally:
        monkeypatch.setenv("EVAL_ENABLED", "true")
        get_settings.cache_clear()


# 23. Distributed Redis-backed rate limiter
def test_distributed_redis_rate_limiter(test_env):
    from app.core.redis_client import redis_manager

    assert redis_manager.check_rate_limit("test-ip-1", limit=2, window_seconds=60) is True
    assert redis_manager.check_rate_limit("test-ip-1", limit=2, window_seconds=60) is True
    assert redis_manager.check_rate_limit("test-ip-1", limit=2, window_seconds=60) is False
    # Separate IP key has independent quota
    assert redis_manager.check_rate_limit("test-ip-2", limit=2, window_seconds=60) is True


# 24. SSE reconnect headers (retry, event ID, Last-Event-ID)
def test_sse_reconnect_retry_and_event_id(client, session_factory):
    actors = _bootstrap_eval(client, riders=1, restaurants=1, customers=1)
    cust = actors["customers"][0]
    order = _create_ready_order(client, actors, event_id="evt_sse_rec_1")
    relay_outbox_events(use_rq=False)

    resp = client.get(
        f"/api/orders/{order['id']}/track?once=true",
        headers={**_auth(cust["token"]), "Last-Event-ID": "41"},
    )
    assert resp.status_code == 200
    assert "retry: 3000" in resp.text
    assert "id: 42" in resp.text
    assert "event: snapshot" in resp.text
    assert "no-transform" in resp.headers.get("cache-control", "")


# 25. Vercel configuration & cloud URL normalization
def test_vercel_config_and_url_normalization(monkeypatch):
    from pathlib import Path
    from app.core.config import Settings

    cfg_path = Path(__file__).resolve().parent.parent / "vercel.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert cfg["fluid"] is True
    assert cfg["regions"] == ["sin1"]
    assert "app/main.py" in cfg["functions"]
    assert "memory" not in cfg["functions"]["app/main.py"]  # Forbidden with Fluid Compute
    assert cfg["daemons"]["worker"]["instances"] == {"sin1": 1}
    assert cfg["daemons"]["worker"]["entrypoint"] == "Dockerfile.worker"
    assert cfg["daemons"]["worker"]["resources"]["requests"]["memory"] == "1Gi"

    s = Settings(database_url="postgres://u:p@ep-cool.ap-southeast-1.aws.neon.tech/neondb?sslmode=require")
    assert s.normalized_database_url == "postgresql+psycopg://u:p@ep-cool.ap-southeast-1.aws.neon.tech/neondb?sslmode=require"

    s_up = Settings(upstash_redis_url="rediss://default:tok@sg.upstash.io:6379")
    assert s_up.effective_redis_url == "rediss://default:tok@sg.upstash.io:6379"


