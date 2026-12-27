"""Live production verification script for Tomato Live.

Usage:
    python scripts/verify_live.py https://tomato-live-backend-bay.vercel.app

Executes safe end-to-end HTTP checks against a deployed instance using clearly labeled eval actors.
"""

import hashlib
import hmac
import json
import sys
import time
import uuid

import httpx

WEBHOOK_SECRET = "whsec_aiopen_r2_test"


def _sign(body: bytes, ts: int | None = None, secret: str = WEBHOOK_SECRET) -> str:
    t = ts if ts is not None else int(time.time())
    sig = hmac.new(secret.encode("utf-8"), f"{t}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"


def verify(base_url: str) -> dict:
    base = base_url.rstrip("/")
    results: dict[str, dict] = {}
    run_id = uuid.uuid4().hex[:6]

    with httpx.Client(timeout=30.0) as client:
        # 1. Health check
        h = client.get(f"{base}/health")
        results["health"] = {"status": h.status_code, "body": h.json() if h.headers.get("content-type", "").startswith("application/json") else h.text}
        assert h.status_code == 200, f"/health failed: {h.status_code} {h.text}"

        # 2. Swagger docs
        d = client.get(f"{base}/docs")
        results["docs"] = {"status": d.status_code}
        assert d.status_code == 200, f"/docs failed: {d.status_code}"

        # 3. Eval actors
        ev = client.post(
            f"{base}/api/eval/actors",
            json={"riders": 2, "restaurants": 1, "customers": 1, "near": {"lat": 30.9010, "lng": 75.8573}, "rider_capacity": 1},
        )
        results["eval_actors"] = {"status": ev.status_code}
        assert ev.status_code == 201, f"/api/eval/actors failed: {ev.status_code} {ev.text}"
        actors = ev.json()
        cust, rest, r1, r2 = actors["customers"][0], actors["restaurants"][0], actors["riders"][0], actors["riders"][1]

        # 4. Idempotent order creation
        idem_key = f"verify-{run_id}"
        order_payload = {"restaurant_id": rest["id"], "items": [{"name": "Smoke Test Bowl", "qty": 1, "price": 199}]}
        o1 = client.post(f"{base}/api/orders", json=order_payload, headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": idem_key})
        o2 = client.post(f"{base}/api/orders", json=order_payload, headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": idem_key})
        assert o1.status_code == 201 and o2.status_code == 201
        order_id = o1.json()["id"]
        assert order_id == o2.json()["id"], "Idempotency-Key returned different order IDs"
        results["order_idempotency"] = {"status": "ok", "order_id": order_id}

        # 5. Payment gate before accept
        gate = client.post(f"{base}/api/orders/{order_id}/status", json={"status": "ACCEPTED"}, headers={"Authorization": f"Bearer {rest['token']}"})
        assert gate.status_code == 422, f"Expected 422 before payment, got {gate.status_code}"
        results["payment_gate"] = {"status": gate.status_code}

        # 6. Webhook invalid signature rejected
        bad_raw = json.dumps({"id": f"evt_bad_{run_id}", "type": "payment.succeeded", "data": {"order_id": order_id, "amount": 199}}).encode()
        bad_wh = client.post(f"{base}/api/payments/webhook", content=bad_raw, headers={"Content-Type": "application/json", "X-Signature": _sign(bad_raw, secret="wrong")})
        assert bad_wh.status_code == 401
        results["webhook_bad_sig"] = {"status": bad_wh.status_code}

        # 7. Webhook valid signature + duplicate ignored
        good_raw = json.dumps({"id": f"evt_ok_{run_id}", "type": "payment.succeeded", "data": {"order_id": order_id, "amount": 199}}).encode()
        wh_headers = {"Content-Type": "application/json", "X-Signature": _sign(good_raw)}
        wh1 = client.post(f"{base}/api/payments/webhook", content=good_raw, headers=wh_headers)
        wh2 = client.post(f"{base}/api/payments/webhook", content=good_raw, headers=wh_headers)
        assert wh1.status_code == 200 and wh1.json()["status"] == "processed"
        assert wh2.status_code == 200 and wh2.json()["status"] == "duplicate_ignored"
        results["webhook_valid_and_dup"] = {"status": "ok", "first": wh1.json()["status"], "second": wh2.json()["status"]}

        # 8. Accept & mark READY (async dispatch queued via outbox)
        acc = client.post(f"{base}/api/orders/{order_id}/status", json={"status": "ACCEPTED"}, headers={"Authorization": f"Bearer {rest['token']}"})
        rdy = client.post(f"{base}/api/orders/{order_id}/status", json={"status": "READY"}, headers={"Authorization": f"Bearer {rest['token']}"})
        assert acc.status_code == 200 and rdy.status_code == 200
        results["order_ready"] = {"status": rdy.json()["status"], "assignment_status": rdy.json()["assignment_status"]}

        # 9. Poll background worker for dispatch offer (up to 15s)
        found_offer = None
        assigned_rider = None
        for _ in range(15):
            for rider in (r1, r2):
                of = client.get(f"{base}/api/riders/{rider['id']}/offers", headers={"Authorization": f"Bearer {rider['token']}"})
                offers = of.json().get("offers", [])
                for item in offers:
                    if item["order_id"] == order_id:
                        found_offer = item
                        assigned_rider = rider
                        break
                if found_offer:
                    break
            if found_offer:
                break
            time.sleep(1.0)
        results["async_dispatch"] = {"status": "ok" if found_offer else "timeout", "offer_found": bool(found_offer)}

        # 10. Accept offer & update rider location
        if found_offer and assigned_rider:
            ac = client.post(
                f"{base}/api/riders/{assigned_rider['id']}/offers/{found_offer['offer_id']}/accept",
                headers={"Authorization": f"Bearer {assigned_rider['token']}"},
            )
            assert ac.status_code == 200
            loc = client.post(
                f"{base}/api/riders/{assigned_rider['id']}/location",
                json={"lat": 30.9035, "lng": 75.8601},
                headers={"Authorization": f"Bearer {assigned_rider['token']}"},
            )
            assert loc.status_code == 200
            results["offer_accept_and_location"] = {"status": "ok", "order_status": ac.json()["order_status"]}

        # 11. SSE live tracking snapshot + reconnect metadata
        sse = client.get(
            f"{base}/api/orders/{order_id}/track?once=true",
            headers={"Authorization": f"Bearer {cust['token']}", "Last-Event-ID": "10"},
        )
        assert sse.status_code == 200 and "event: snapshot" in sse.text
        assert "retry: 3000" in sse.text and "id: 11" in sse.text
        results["sse_track"] = {
            "status": sse.status_code,
            "content_type": sse.headers.get("content-type"),
            "reconnect_headers": "verified",
        }

        # 12. Grounded AI support
        sup = client.post(f"{base}/api/support/ask", json={"order_id": order_id, "question": "Where is my order?"}, headers={"Authorization": f"Bearer {cust['token']}"})
        assert sup.status_code == 200 and sup.json().get("grounded") is True
        results["support_ask"] = {"status": sup.status_code, "delay_classification": sup.json().get("delay_classification")}

    return results


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python scripts/verify_live.py https://tomato-live-backend-bay.vercel.app")
        sys.exit(2)
    out = verify(sys.argv[1])
    print(json.dumps(out, indent=2))
