# Tomato Live — System Architecture

## 1. Overview & Design Goals

Tomato Live is a concurrency-safe food-order dispatch and real-time tracking backend engineered for **50,000 orders/day** in a single metro area (~0.58 orders/sec average; 4–6 orders/sec peak assuming 8–10x lunch/dinner spike).

Core guarantees:
- **Zero duplicate assignments** (enforced at DB constraint level, not just app code).
- **Zero rider capacity overruns** (`reserved_count + active_count <= capacity` CHECK constraint + atomic conditional UPDATE).
- **No dispatch inside HTTP request handlers** (transactional outbox + Redis/RQ background workers).
- **Strict state separation** between restaurant preparation status (`orders.status`), payment state (`orders.payment_status`), and courier dispatch state (`orders.assignment_status`).
- **Evidence-grounded support** with zero hallucinated status, location, or ETA values.

## 2. System Architecture Diagram

```mermaid
flowchart LR
    subgraph Clients["Actors & Clients"]
        C["Customer App"]
        R["Restaurant Portal"]
        D["Rider App (5s GPS Ping)"]
        P["Payment Provider Webhook"]
        E["Evaluator / Admin"]
    end

    subgraph API["FastAPI Web Service (Vercel Fluid Compute - sin1)"]
        MW["Middleware: Request ID, JSON Logs, CORS, Redis Rate Limit"]
        ORD["Orders & State Machine"]
        PAY["Payment Webhook (HMAC-SHA256)"]
        LOC["Rider Location Ingestion"]
        SSE["SSE Stream (/track)"]
        SUP["Grounded AI Support"]
    end

    subgraph Data["State & Messaging"]
        PG[("PostgreSQL 16\n(ACID, Row Locks, Outbox, Constraints)")]
        RD[("Redis 7\n(GEO Index, RQ Queue, Pub/Sub, Heartbeat)")]
    end

    subgraph Worker["Background Worker Process (Vercel Daemon - sin1, Public Beta)"]
        OR["Outbox Relay Thread"]
        EXP["Offer Expiration Reaper (30s TTL)"]
        RQW["RQ Dispatch Worker"]
    end

    C -->|POST /api/orders\nIdempotency-Key| MW
    C -->|GET /api/orders/:id/track SSE| SSE
    C -->|POST /api/support/ask| SUP
    R -->|POST /api/orders/:id/status| ORD
    P -->|X-Signature HMAC| PAY
    D -->|POST /api/riders/:id/location| LOC
    D -->|GET/POST offers| ORD
    E -->|POST /api/eval/actors| MW

    MW --> ORD
    ORD -->|TX: Order + Event + Outbox| PG
    PAY -->|TX: PaymentEvent UNIQUE| PG
    LOC -->|Update last_lat/lng| PG
    LOC -->|GEOADD + TTL 60s| RD
    LOC -->|PUBLISH order:id:events| RD
    RD -->|SUBSCRIBE| SSE
    SSE -.->|Fallback Poll| PG
    SUP --> PG

    OR -->|Poll PENDING outbox| PG
    OR -->|Enqueue dispatch job| RD
    RQW -->|Consume RQ job| RD
    RQW -->|GEOSEARCH nearest| RD
    RQW -->|Atomic reserve + offer| PG
    RQW -->|PUBLISH offer_created| RD
    EXP -->|Expire stale offers & requeue| PG
```

## 3. Component Responsibilities

| Component | Responsibility |
|---|---|
| `app/main.py` | App factory, lifespan, CORS, `X-Request-ID`, structured JSON logging, rate limiter, unified error envelope |
| `app/api/deps.py` | JWT bearer verification, DB active-user lookup, role guards |
| `app/services/order_state.py` | Transactional state machine, role-to-transition checks, payment gate, cancellation cleanup, outbox write |
| `app/services/dispatch.py` | Nearest-rider selection, atomic capacity reservation, offer creation, atomic accept/reject, expiration & reassignment |
| `app/services/location.py` | Coordinate validation, DB persistence, Redis GEO indexing, 60s TTL freshness, Pub/Sub fan-out |
| `app/services/eta.py` | Documented fallback ETA (`Haversine * 1.25 / 25 km/h`), rider online check, order serializer |
| `app/services/support.py` | Deterministic, evidence-grounded Q&A classifying real delay causes |
| `app/workers/run_worker.py` | Combined outbox relay + offer expiration reaper + RQ worker with heartbeat & graceful shutdown |

## 4. Database Schema & Integrity Constraints

```mermaid
erDiagram
    USERS ||--o| RESTAURANTS : owns
    USERS ||--o| RIDERS : operates
    USERS ||--o{ ORDERS : places
    RESTAURANTS ||--o{ ORDERS : prepares
    ORDERS ||--o{ ORDER_EVENTS : records
    ORDERS ||--o{ PAYMENT_EVENTS : verifies
    ORDERS ||--o{ RIDER_OFFERS : offers
    ORDERS ||--o| ORDER_ASSIGNMENTS : assigns
    RIDERS ||--o{ RIDER_OFFERS : receives
    RIDERS ||--o{ ORDER_ASSIGNMENTS : fulfills

    RIDERS {
        string id PK
        int capacity "CHECK >= 1"
        int reserved_count "CHECK >= 0"
        int active_count "CHECK >= 0, reserved+active <= capacity"
        bool is_available
        float last_lat "CHECK -90..90"
        float last_lng "CHECK -180..180"
        datetime last_seen_at
    }

    ORDERS {
        string id PK
        string customer_id FK
        string restaurant_id FK
        string assigned_rider_id FK
        string status "PLACED|ACCEPTED|READY|PICKED_UP|DELIVERED|CANCELLED"
        string payment_status "PENDING|SUCCEEDED|FAILED"
        string assignment_status "UNASSIGNED|DISPATCHING|OFFERED|ASSIGNED|NO_RIDER_AVAILABLE|CANCELLED"
        string idempotency_key "UNIQUE(customer_id, idempotency_key)"
    }

    RIDER_OFFERS {
        string id PK
        string order_id FK
        string rider_id FK
        string status "PENDING|ACCEPTED|REJECTED|EXPIRED|CANCELLED"
        datetime expires_at
        bool capacity_released
    }

    ORDER_ASSIGNMENTS {
        string id PK
        string order_id "UNIQUE (strict 1:1)"
        string rider_id FK
        string offer_id "UNIQUE"
        bool is_active
    }

    PAYMENT_EVENTS {
        string id PK
        string event_id "UNIQUE (webhook idempotency)"
        string order_id FK
    }

    OUTBOX_EVENTS {
        string id PK
        string event_type
        string aggregate_id
        string status "PENDING|PUBLISHED|PROCESSED|FAILED"
        int attempts
        datetime next_retry_at
    }
```

Critical database-level invariants:
1. `uq_order_customer_idempotency`: `UNIQUE(customer_id, idempotency_key)` prevents duplicate orders on retries.
2. `ix_payment_events_event_id`: `UNIQUE(event_id)` prevents duplicate payment webhook processing.
3. `uq_one_pending_offer_per_order`: partial unique index on `rider_offers(order_id) WHERE status = 'PENDING'` guarantees at most one active offer per order.
4. `uq_order_assignments_order_id`: `UNIQUE(order_id)` guarantees no order can ever be assigned to two riders simultaneously.
5. `ck_rider_capacity_limit`: `CHECK(reserved_count + active_count <= capacity)` guarantees zero capacity overruns even under race conditions.

## 5. Dispatch Lifecycle & Queue Workflow

```mermaid
sequenceDiagram
    participant R as Restaurant
    participant API as FastAPI
    participant PG as PostgreSQL
    participant OR as Outbox Relay
    participant RD as Redis / RQ
    participant W as Dispatch Worker
    participant D as Rider

    R->>API: POST /api/orders/:id/status {READY}
    API->>PG: BEGIN TX; UPDATE order=READY, assignment=DISPATCHING; INSERT outbox(DISPATCH_ORDER); COMMIT
    API-->>R: 200 OK (no rider selection in request!)

    OR->>PG: SELECT pending outbox FOR UPDATE SKIP LOCKED
    OR->>RD: ENQUEUE process_dispatch_job(order_id)
    W->>RD: Pop job & GEOSEARCH riders:geo
    W->>PG: SELECT order FOR UPDATE
    W->>PG: UPDATE riders SET reserved_count += 1 WHERE reserved+active < capacity
    W->>PG: INSERT rider_offers (status=PENDING, expires_at=now+30s)
    W->>RD: PUBLISH order:id:events (offer_created)

    alt Rider accepts within 30s
        D->>API: POST /api/riders/:id/offers/:offerId/accept
        API->>PG: Conditional UPDATE PENDING->ACCEPTED (expires_at > now)
        API->>PG: reserved_count -= 1, active_count += 1; INSERT order_assignments
        API->>RD: PUBLISH rider_assigned (order.status stays READY!)
        API-->>D: 200 OK
    else Rider rejects or 30s expires
        W->>PG: UPDATE PENDING->EXPIRED; reserved_count -= 1; INSERT outbox(DISPATCH_ORDER)
        D->>API: Late accept attempt
        API-->>D: 409 OFFER_EXPIRED
        W->>PG: Select next nearest eligible rider (excluding prior riders)
    end
```

## 6. Concurrency Strategy (Defense in Depth)

1. **Row-level locking (`SELECT ... FOR UPDATE`):** Serializes concurrent operations on the same `Order` or `RiderOffer` on PostgreSQL. `SKIP LOCKED` allows multiple outbox relays and offer reapers to run in parallel without blocking.
2. **Conditional atomic `UPDATE`s (`synchronize_session=False`):**
   - Capacity reservation checks `is_available`, `last_seen_at >= now - 60s`, and `reserved_count + active_count < capacity` inside the `UPDATE ... WHERE`.
   - Offer acceptance checks `status = 'PENDING' AND expires_at > now` inside the `UPDATE ... WHERE`.
   - Capacity release guards on `capacity_released = false` so double-release is impossible.
3. **Database constraints as final arbiter:** Partial unique index on pending offers, unique `order_id` on `order_assignments`, unique `event_id` on `payment_events`, and `CHECK` constraints on `riders` make invalid states unrepresentable.

## 7. Payment Lifecycle & Security

1. Read exact raw bytes (`await request.body()`) before JSON parsing.
2. Parse `X-Signature: t=<unix_seconds>,v1=<hex_hmac>`.
3. Reject if `|now - t| > WEBHOOK_TOLERANCE_SECONDS` (replay protection).
4. Compute `HMAC-SHA256(WEBHOOK_SECRET, f"{t}.".encode() + raw_body)` and compare with `hmac.compare_digest` (constant-time).
5. Deduplicate by `UNIQUE(event_id)` in `payment_events`.
6. Only `payment.succeeded` flips `order.payment_status = SUCCEEDED`, unblocking `PLACED -> ACCEPTED`.

## 8. Location Tracking & Fallback ETA Model

- Riders ping `POST /api/riders/{id}/location` every ~5 seconds.
- Coordinates are validated (`-90..90`, `-180..180`).
- Written to PostgreSQL (`riders.last_lat/lng/last_seen_at`) and Redis:
  - `GEOADD riders:geo <lng> <lat> <rider_id>`
  - `HSET rider:{id}:loc ...` with **TTL = 60s**
- Offline detection: a rider is considered **offline** if `is_available = false`, the Redis TTL key has expired, OR `now - last_seen_at > 60s`.
- **Fallback ETA Model:**
  - `estimated_road_km = haversine_km(from, to) * 1.25`
  - `travel_minutes = max(1.0, (estimated_road_km / 25.0) * 60)`
  - Prior to pickup: `max(prep_remaining_minutes, rider_to_restaurant_minutes) + restaurant_to_customer_minutes`.
  - After pickup: `rider_to_customer_minutes`.
  - Explicitly labeled as `haversine_x1.25_urban_speed_fallback` (not live traffic).

## 9. Vercel Hosting Constraints & Failure Handling

- **SSE duration & reconnect:** Vercel Hobby Python Fluid Compute caps function duration at **300s**. `track_order_sse` sets `sse_max_duration_seconds=240`, emits `retry: 3000`, attaches incrementing `id:` fields, honors `Last-Event-ID` with a fresh authoritative DB snapshot on reconnect, sends 15s keep-alive heartbeats, and closes cleanly on terminal `DELIVERED`/`CANCELLED` events or `event: timeout`.
- **Daemon lifecycle:** `vercel.json` runs `app.workers.run_worker` via **Vercel Daemons (Public Beta)** (`sin1`, `1Gi` memory, `30s` `SIGTERM` grace period). Daemons run on **production deployments only** during the beta.
- **Distributed rate limiting:** Requests use a Redis ZSET sliding window across Fluid Compute instances, gracefully falling back to per-instance in-memory limiting if Redis is unreachable.
- **Connection pooling:** On Vercel (`VERCEL=1`), SQLAlchemy caps per-instance pool size to `pool_size=3, max_overflow=5, pool_recycle=300` so concurrent instances do not exhaust Neon Postgres connection limits.
- **DB commit succeeds, Redis temporarily down:** The `DISPATCH_ORDER` row is safely committed in `outbox_events`. When Redis recovers, the relay thread publishes it automatically with exponential backoff (up to 60s cap, max 10 attempts).
- **Redis restarts (cold GEO cache):** `_get_candidate_riders()` seamlessly falls back to a filtered SQL Haversine query across `riders` indexed on `(is_available, last_seen_at)`.
- **SSE Pub/Sub drop:** `track_order_sse` falls back to lightweight DB state comparison polling so connected clients never miss terminal transitions (`DELIVERED` / `CANCELLED`).
- **Worker crash / deploy restart:** Graceful `SIGTERM` handler stops polling loops and drains the current job; Redis heartbeat TTL (`30s`) exposes worker liveness on `GET /health`.

## 10. Scaling Strategy (50k -> 500k+ Orders/Day)

At 50,000 orders/day (~5 peak orders/sec, ~100–300 active riders sending pings every 5s = ~20–60 writes/sec), a single PostgreSQL instance + Redis + 1–2 API & worker replicas handles load comfortably.

To scale 10x further:
1. **Horizontal API & Worker replicas:** Stateless JWT auth + `FOR UPDATE SKIP LOCKED` outbox relays + multi-consumer RQ workers scale linearly.
2. **Database read replicas & partitioning:** Route read-only `/api/orders/{id}` and `/api/support/ask` queries to replicas; partition `order_events` and `outbox_events` monthly by `created_at`.
3. **Batch location ingestion:** Buffer 5s rider pings in Redis and flush to PostgreSQL in batched upserts every 15–30s while keeping Redis GEO hot.
4. **Connection pooling:** Place PgBouncer in transaction mode in front of PostgreSQL as container count grows.
5. **Routing provider swap:** Replace `estimate_travel_minutes()` with OSRM/Mapbox/Google Routes matrix calls behind a cached adapter, retaining the Haversine fallback on timeout.
