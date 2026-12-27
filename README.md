# Tomato Live — Food-Order Dispatch & Real-Time Tracking Backend

Production-grade backend for high-concurrency food delivery dispatch and live order tracking, built for **AccioJob AI Open Round 2**.

Designed for **50,000 orders/day** (~0.58 orders/sec average, ~4–6 orders/sec peak) in a single city with atomic rider capacity enforcement, zero duplicate assignments, outbox-backed asynchronous dispatch, 30-second offer expiration/reassignment, Redis GEO spatial indexing, Server-Sent Events (SSE) live tracking, HMAC-SHA256 payment webhook verification, and evidence-grounded AI support.

## Key Links

- **GitHub Repository:** https://github.com/ShubhamSingh3949/tomato-live-backend
- **Production Vercel API URL:** https://tomato-live-backend-bay.vercel.app *(region: `sin1` Singapore — Python Fluid Compute)*
- **Swagger / OpenAPI Docs:** https://tomato-live-backend-bay.vercel.app/docs
- **Health Check:** https://tomato-live-backend-bay.vercel.app/health
- **Architecture Documentation:** [ARCHITECTURE.md](./ARCHITECTURE.md)
- **Vercel Configuration:** [vercel.json](./vercel.json) *(API + Vercel Daemon worker `sin1`)*
- **Database:** Neon PostgreSQL 18.7 (`tomato-live-db`, free `free_v3`, region `sin1`, Alembic `0001_initial`) — **LIVE & VERIFIED**
- **Redis:** Upstash Redis (`tomato-live-redis`, free `free`, region `sin1`, `eviction=false`) — **pending browser terms acceptance**

## Features

1. **Authentication & RBAC:** JWT bearer auth (`customer`, `restaurant`, `rider`, `admin`) with bcrypt password hashing.
2. **Order State Machine:** Strict transactional transitions `PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED` (plus guarded `CANCELLED`). Acceptance strictly requires `payment_status == SUCCEEDED`. Duplicate same-state transitions are idempotent.
3. **Idempotent Order Creation:** `POST /api/orders` supports the `Idempotency-Key` header enforced by a composite unique constraint `(customer_id, idempotency_key)`.
4. **Payment Webhook Verification:** `POST /api/payments/webhook` validates `X-Signature: t=<unix_seconds>,v1=<hex_hmac>` over the exact raw request body (`HMAC-SHA256(secret, "<t>.<raw_body>")`), enforces timestamp tolerance/replay protection, and deduplicates events via `UNIQUE(event_id)`.
5. **Outbox-Backed Async Dispatch Engine:** Marking an order `READY` persists a `DISPATCH_ORDER` outbox row in the **same DB transaction** — rider selection never runs inside the HTTP request. Background workers relay outbox events to Redis/RQ and execute concurrency-safe rider selection.
6. **Concurrency-Safe Rider Offers & Reassignment:**
   - Redis GEO nearest-rider search (with SQL Haversine fallback on cold cache).
   - Excludes offline riders (`is_available = false` or `last_seen_at` older than 60s).
   - Atomic capacity reservation (`UPDATE riders SET reserved_count = reserved_count + 1 WHERE reserved_count + active_count < capacity`).
   - 30-second offer expiration enforced both on read/accept and by the background reaper loop.
   - Late acceptance after expiration is rejected with `409 OFFER_EXPIRED`, capacity is released, and reassignment is queued to the next eligible rider.
   - Partial unique index `uq_one_pending_offer_per_order` and `UNIQUE(order_id)` on `order_assignments` guarantee zero duplicate assignments at the database layer.
   - Rider assignment **never** mutates restaurant preparation status (`order.status` stays `READY`).
7. **Live Location Tracking & Fallback ETA:** Riders send pings to `POST /api/riders/{id}/location`, updating PostgreSQL, Redis GEO (`riders:geo`), and Redis Pub/Sub (`order:{id}:events`). `GET /api/orders/{id}/track` streams Server-Sent Events (SSE) with a documented Haversine fallback ETA model (`distance_km * 1.25 road factor / 25 km/h` — never fabricated traffic data).
8. **Evidence-Grounded AI Support:** `POST /api/support/ask` queries live DB orders, offers, timestamps, and rider coordinates, classifies delays deterministically (`PAYMENT_PENDING`, `RESTAURANT_PREP_DELAY`, `RIDER_ASSIGNMENT_DELAY`, `DELIVERY_DELAY`, `ON_TRACK`, `UNAVAILABLE`, etc.), and never hallucinates missing data.
9. **Evaluator Compatibility:** `POST /api/eval/actors` (gated behind `EVAL_ENABLED`) provisions riders, restaurants, customers, and JWT tokens near any coordinate.
10. **Observability & Safety:** Structured JSON logging, `X-Request-ID` tracing, **Redis-backed distributed sliding-window rate limiting** (with automatic local fallback), graceful worker shutdown (`SIGINT`/`SIGTERM`), and comprehensive `/health` checks (DB, Redis, queue depth, worker heartbeat, pending outbox count, runtime/region).

## Technology Stack

- **Runtime:** Python 3.12+ (Docker image: `python:3.12-slim`)
- **API:** FastAPI, Pydantic v2, Uvicorn
- **Database:** PostgreSQL 16 (SQLAlchemy 2.x, psycopg v3, Alembic migrations)
- **Cache / Queue / GEO / PubSub:** Redis 7, RQ
- **Auth & Crypto:** PyJWT (HS256), bcrypt, HMAC-SHA256 (`hmac.compare_digest`)
- **Testing:** Pytest, HTTPX, FakeRedis
- **Platform:** Vercel Python Fluid Compute (`sin1`) + Vercel Daemons Public Beta (`Dockerfile.worker`) + Marketplace Neon Postgres & Upstash Redis
- **Containers & Local Dev:** Docker, Docker Compose

## Project Structure

```text
tomato-live-backend/
├── alembic/
│   ├── env.py
│   ├── script.py.mako
│   └── versions/0001_initial.py
├── app/
│   ├── api/
│   │   ├── deps.py                # JWT auth & role guards
│   │   ├── routes_auth.py         # /api/auth/*
│   │   ├── routes_eval.py         # /api/eval/actors
│   │   ├── routes_health.py       # /health
│   │   ├── routes_orders.py       # /api/orders/* + SSE /track
│   │   ├── routes_payments.py     # /api/payments/webhook
│   │   ├── routes_restaurants.py  # /api/restaurants/*
│   │   ├── routes_riders.py       # /api/riders/* (location, offers, accept/reject)
│   │   └── routes_support.py      # /api/support/ask
│   ├── core/
│   │   ├── config.py              # Pydantic Settings
│   │   ├── database.py            # SQLAlchemy engine & pooling
│   │   ├── exceptions.py          # Consistent HTTP errors
│   │   ├── logging.py             # Structured JSON logs
│   │   ├── redis_client.py        # GEO, Pub/Sub, RQ, heartbeats
│   │   ├── security.py            # JWT, bcrypt, HMAC webhook verification
│   │   └── utils.py               # UTC helpers, Haversine ETA model
│   ├── models/entities.py         # All SQLAlchemy 2 ORM models & constraints
│   ├── schemas/api.py             # Pydantic v2 request/response schemas
│   ├── services/
│   │   ├── dispatch.py            # Atomic dispatch, accept, reject, expire
│   │   ├── eta.py                 # ETA calculation & order serialization
│   │   ├── events.py              # OrderEvent, OutboxEvent, Pub/Sub helpers
│   │   ├── location.py            # Location ingestion & live fan-out
│   │   ├── order_state.py         # Order state machine & cancellation rules
│   │   └── support.py             # Grounded deterministic AI support
│   ├── workers/
│   │   ├── run_worker.py          # Outbox relay + reaper + RQ worker process
│   │   └── tasks.py               # Job & cycle handlers
│   └── main.py                    # FastAPI app, middleware, exception handlers
├── scripts/load_simulation.py     # 200-order / 100-rider benchmark script
├── tests/
│   ├── conftest.py
│   └── test_tomato_live.py        # 13 comprehensive test suites
├── .env.example
├── alembic.ini
├── docker-compose.yml
├── Dockerfile
├── pytest.ini
├── requirements.txt
├── vercel.json
├── ARCHITECTURE.md
└── README.md
```

## API Endpoints

| Method | Endpoint | Auth | Description |
|---|---|---|---|
| `GET` | `/health` | Public | DB, Redis, worker heartbeat, queue depth, outbox count |
| `GET` | `/docs` | Public | Interactive OpenAPI / Swagger UI |
| `POST` | `/api/auth/register` | Public | Register customer, restaurant, or rider |
| `POST` | `/api/auth/login` | Public | Authenticate and obtain JWT access token |
| `GET` | `/api/auth/me` | Bearer | Current user profile & linked IDs |
| `GET` | `/api/restaurants` | Public | List restaurants |
| `POST` | `/api/restaurants` | Restaurant/Admin | Create restaurant |
| `POST` | `/api/orders` | Customer/Admin | Create order (supports `Idempotency-Key` header) |
| `GET` | `/api/orders` | Bearer | List orders scoped by actor role |
| `GET` | `/api/orders/{id}` | Bearer | Order details, ETA, rider location, event timeline |
| `POST` | `/api/orders/{id}/status` | Role-scoped | Validated state transition (`ACCEPTED`, `READY`, `PICKED_UP`, `DELIVERED`, `CANCELLED`) |
| `GET` | `/api/orders/{id}/track` | Bearer | SSE live tracking stream (`?once=true` for snapshot check) |
| `GET` | `/api/riders/{id}` | Bearer | Rider profile, capacity, availability, online state |
| `POST` | `/api/riders/{id}/availability` | Rider/Admin | Toggle explicit online/offline availability |
| `POST` | `/api/riders/{id}/location` | Rider/Admin | Ingest GPS ping, update Redis GEO, notify SSE streams |
| `GET` | `/api/riders/{id}/offers` | Rider/Admin | List live `PENDING` dispatch offers for rider |
| `POST` | `/api/riders/{id}/offers/{offerId}/accept` | Rider/Admin | Atomically accept non-expired offer |
| `POST` | `/api/riders/{id}/offers/{offerId}/reject` | Rider/Admin | Reject offer, free capacity, queue reassignment |
| `POST` | `/api/payments/webhook` | HMAC `X-Signature` | Idempotent payment webhook processor |
| `POST` | `/api/support/ask` | Bearer | Evidence-grounded order & delay Q&A |
| `POST` | `/api/eval/actors` | Public if `EVAL_ENABLED=true` | Provision test riders, restaurants, customers, and tokens |

## Local Setup

### Option A: Docker Compose (Recommended)

```bash
cp .env.example .env
docker compose up --build
```

Services started:
- **API:** `http://localhost:8000` (Swagger: `http://localhost:8000/docs`)
- **Worker:** Background RQ + outbox relay + offer expiration reaper
- **PostgreSQL 16:** `localhost:5432`
- **Redis 7:** `localhost:6379`

### Option B: Python Virtual Environment

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env

# Run database migrations
alembic upgrade head

# Terminal 1: Start API server
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

# Terminal 2: Start background worker
python -m app.workers.run_worker
```

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg://...` | PostgreSQL connection URL (`postgres://` auto-normalized; also supports `DATABASE_URL_POOLED` / `POSTGRES_URL`) |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis URL for GEO, RQ queue, Pub/Sub, rate limit, heartbeat (supports TLS `rediss://` & `UPSTASH_REDIS_URL` fallback) |
| `JWT_SECRET` | *(required in prod)* | HS256 signing secret (use >= 32 bytes) |
| `WEBHOOK_SECRET` | `whsec_aiopen_r2_test` | Payment webhook HMAC-SHA256 shared secret |
| `WEBHOOK_TOLERANCE_SECONDS` | `300` | Allowed clock skew / replay window in seconds |
| `EVAL_ENABLED` | `true` | Enables `POST /api/eval/actors` helper endpoint |
| `ENVIRONMENT` | `development` | `development`, `test`, or `production` |
| `DISPATCH_OFFER_TTL_SECONDS` | `30` | Offer expiration window |
| `RIDER_OFFLINE_AFTER_SECONDS` | `60` | Offline detection threshold without GPS ping |
| `ETA_AVG_SPEED_KMH` | `25.0` | Assumed urban delivery speed for fallback ETA |

## Payment Webhook Example

Signature header format:
`X-Signature: t=<unix_seconds>,v1=<hex_hmac>` where HMAC is `HMAC-SHA256(secret, "<t>.<raw_body>")`.

```bash
BODY='{"id":"evt_1001","type":"payment.succeeded","data":{"order_id":"<ORDER_ID>","amount":250}}'
TS=$(date +%s)
SIG=$(python -c "import hmac,hashlib; print(hmac.new(b'whsec_aiopen_r2_test', f'$TS.$BODY'.encode(), hashlib.sha256).hexdigest())")

curl -X POST http://localhost:8000/api/payments/webhook \
  -H "Content-Type: application/json" \
  -H "X-Signature: t=$TS,v1=$SIG" \
  -d "$BODY"
```

## Evaluator Quick Flow

```bash
# 1. Create actors
curl -X POST http://localhost:8000/api/eval/actors \
  -H "Content-Type: application/json" \
  -d '{"riders":10,"restaurants":2,"customers":5,"near":{"lat":30.9010,"lng":75.8573},"rider_capacity":2}'

# 2. Place order with Idempotency-Key
curl -X POST http://localhost:8000/api/orders \
  -H "Authorization: Bearer <CUSTOMER_TOKEN>" \
  -H "Idempotency-Key: order-key-001" \
  -H "Content-Type: application/json" \
  -d '{"restaurant_id":"<RESTAURANT_ID>","items":[{"name":"Biryani","qty":1,"price":250}]}'

# 3. Verify SSE live tracking
curl -N -H "Authorization: Bearer <CUSTOMER_TOKEN>" \
  http://localhost:8000/api/orders/<ORDER_ID>/track
```

## Testing & Verification

Run the automated test suite:

```bash
pytest -v
```

Measured test result (`Python 3.14.7`, SQLite WAL + FakeRedis):
- **19 / 19 passed** in **10.71s** covering:
  - Health check & OpenAPI docs
  - Customer registration/login & `/me`
  - Role-based authorization across customer/restaurant/rider/admin
  - Order creation & `Idempotency-Key` deduplication
  - State machine transitions & payment gating before `ACCEPTED`
  - Webhook HMAC signature validation, replay protection & duplicate event prevention
  - Location updates, 60s offline exclusion & nearest-rider selection
  - Rider capacity enforcement (`reserved_count + active_count <= capacity`)
  - 5 simultaneous offer acceptances (strictly 1 succeeds, 4 receive `409`)
  - Offer expiration, late acceptance rejection (`409 OFFER_EXPIRED`) & automatic reassignment
  - 6 concurrent dispatch workers on the same order (strictly 1 pending offer created)
  - SSE live tracking stream (`text/event-stream`, `event: snapshot`, `retry: 3000`, `id:`, `Last-Event-ID`)
  - Evidence-grounded AI support answers (including missing orders & delay classification)
  - Full lifecycle (`reject -> reassign -> accept -> PICKED_UP -> DELIVERED`) & active capacity release
  - PostgreSQL dialect SQL compilation (`FOR UPDATE SKIP LOCKED`, CHECK constraints, partial unique index)
  - Evaluator endpoint flag enforcement (`EVAL_ENABLED=false` returns `403`)
  - Distributed Redis sliding-window rate limiter
  - `vercel.json` configuration schema & Neon/Upstash URL normalization

Run the load simulation (200 orders, 100 moving riders, 8 concurrent workers):

```bash
python scripts/load_simulation.py
```

Measured simulation output (`sqlite-wal+fakeredis`, 8 threads):
- **Orders dispatched:** `200 / 200` (0 failures)
- **Location updates:** `100` riders in `595.76 ms`
- **Dispatch throughput:** `54.6 orders/sec` (`3.663 s` total for 200 orders)
- **Dispatch latency:** p50 = `61.2 ms`, p95 = `485.15 ms`, p99 = `1993.93 ms`
- **Offers accepted:** `200 / 200` (0 conflicts, `1.763 s`)
- **Invariants verified:**
  - `duplicate_assignments`: **0** (`200` total, `200` distinct orders)
  - `duplicate_pending_offers`: **0**
  - `riders_over_capacity`: **0** (`max_rider_load: 3`, capacity: `3`)

Live production verification script:

```bash
python scripts/verify_live.py https://tomato-live-backend-bay.vercel.app
```

*(Note: SQLite serializes writes across threads on one file lock, explaining the p99 tail; PostgreSQL row-level locking removes this global write bottleneck in production.)*

## Deploying on Vercel (`sin1` Singapore)

1. Link the repository in Vercel Dashboard (**Add New Project -> Import `ShubhamSingh3949/tomato-live-backend`**) or via CLI: `vercel link`.
2. Provision **Neon Postgres** and **Upstash Redis** via Vercel Marketplace (`vercel install neon`, `vercel install upstash`) in Singapore, ensuring `DATABASE_URL` and `REDIS_URL` (TLS `rediss://`) are configured.
3. Set production environment variables: `ENVIRONMENT=production`, `JWT_SECRET` (strong random >= 32 bytes), `WEBHOOK_SECRET=whsec_aiopen_r2_test`, `EVAL_ENABLED=true`, `CORS_ORIGINS=*`.
4. Run Alembic migrations against the real PostgreSQL database: `alembic upgrade head`.
5. Deploy to production (`vercel --prod` or push to `main`). [vercel.json](./vercel.json) configures:
   - **API:** FastAPI on Python Fluid Compute (`app/main.py`, region `sin1`, `maxDuration: 300`, SSE safely capped at `240s` with `retry: 3000` + `Last-Event-ID`).
   - **Background Worker:** **Vercel Daemon (Public Beta)** running `python -m app.workers.run_worker` from [Dockerfile.worker](./Dockerfile.worker) (`instances: { sin1: 1 }`, `memory: 1Gi`, `terminationGracePeriodSeconds: 30`). Note: Daemons run on **production deployments only** during the beta.
6. Verify live health & full flow with `python scripts/verify_live.py https://tomato-live-backend-bay.vercel.app`.
