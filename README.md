# Tomato Live

Order dispatch and live tracking backend. Customers place paid orders, restaurants mark food ready, a queue worker offers the order to the nearest free rider, and customers follow the rider over SSE.

Repository: [https://github.com/anuja112/Tomato-Live](https://github.com/anuja112/Tomato-Live)

OpenAPI docs: [`/docs`](http://localhost:8000/docs)

## Setup

### Docker Compose (PostgreSQL + Redis)

```bash
docker compose up --build
```

API: http://localhost:8000  
Docs: http://localhost:8000/docs

### Local Python

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
copy .env.example .env   # Windows
# cp .env.example .env   # macOS / Linux
```

Edit `.env`. For a quick local run, keep SQLite and leave `REDIS_URL` empty. For deployment, set PostgreSQL and Redis URLs.

```bash
uvicorn app.main:app --reload --port 8000
```

### Tests

```bash
pytest -q
```

G2 simulator, after the API is running:

```bash
python scripts/simulate.py --riders 100 --orders 200
python scripts/simulate.py --riders 100 --orders 300 --timeout 120
```

## Environment

See [`.env.example`](.env.example).

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | SQLite or PostgreSQL |
| `REDIS_URL` | Redis GEO store. Empty uses an in-process store for local/tests |
| `JWT_SECRET` | HS256 signing secret |
| `PAYMENT_WEBHOOK_SECRET` | Set to `whsec_aiopen_r2_test` for evaluation |
| `ENABLE_EVAL_ACTORS` | Enables `POST /api/eval/actors` |
| `OFFER_TTL_SECONDS` | Offer lifetime, default 30 |
| `LOCATION_OFFLINE_SECONDS` | Rider offline cutoff, default 60 |
| `DISPATCH_RADIUS_KM` | Nearest-rider search radius |
| `OPENAI_API_KEY` | Optional. Support still answers from tools if unset |
| `ENABLE_BATCHING` | Prefer a rider who already has a nearby pickup and spare capacity |
| `ENABLE_SURGE` | Expand search radius when READY orders exceed free rider slots |
| `RATE_LIMIT_ENABLED` | In-process request limiting |
| `RATE_LIMIT_PER_MINUTE` | Per-token or per-IP cap, default 3000 |
| `DISPATCH_POLL_MS` | Worker poll interval, default 50 |

## Test logins

There are no fixed customer passwords. With `ENABLE_EVAL_ACTORS=true`:

```bash
curl -s -X POST http://localhost:8000/api/eval/actors \
  -H "Content-Type: application/json" \
  -d "{\"riders\":1,\"restaurants\":1,\"customers\":1,\"near\":{\"lat\":12.9716,\"lng\":77.5946},\"rider_capacity\":2}"
```

Use the returned `token` values as `Authorization: Bearer <token>`.

Admin login, if seeded:

- email: `ADMIN_EMAIL` (default `admin@tomato.local`)
- password: `ADMIN_PASSWORD`

Register other roles with `POST /api/auth/register`.

## API

Protected routes use `Authorization: Bearer <JWT>`.

Errors use one format:

```json
{"error":{"code":"VALIDATION_ERROR","message":"Request validation failed"}}
```

### Auth

- `POST /api/auth/register` `{email, password, role, name?, lat?, lng?, capacity?}`
- `POST /api/auth/login` `{email, password}`
- `GET /api/auth/me`

Roles: `customer`, `restaurant`, `rider`, `admin`.

### Orders

`POST /api/orders` requires `Idempotency-Key`.

```json
{
  "restaurant_id": "<restaurant-id>",
  "delivery": {"lat": 12.98, "lng": 77.61},
  "total": 350
}
```

`items` may be sent instead of `total`: `[{"name":"Bowl","quantity":1,"unit_price":18.5}]`.

The response includes `id`, `status`, and `total`. Replaying the same key and body returns the same order. Reusing the key with a different body returns `409`.

- `GET /api/orders/:id`
- `POST /api/orders/:id/status` `{ "status": "ACCEPTED" | "READY" | "PICKED_UP" | "DELIVERED" | "CANCELLED" }`

Legal flow: `PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED`. Cancellation is allowed from `PLACED`, `ACCEPTED`, and `READY`. A restaurant can accept only after payment succeeds.

### Payments

```http
POST /api/payments/webhook
X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>
```

```json
{"id":"evt_1","type":"payment.succeeded","data":{"order_id":"<id>","amount":350}}
```

Forged or stale signatures return `401`. Replayed event ids return `200` with `"duplicate": true`.

### Riders and dispatch

- `POST /api/riders/:id/location` `{ "lat": 12.97, "lng": 77.59 }`
- `GET /api/riders/:id/offers` → `{ "offers": [{ "offer_id", "order_id" }] }`
- `POST /api/riders/:id/offers/:offerId/accept`

When an order becomes `READY`, the HTTP handler only enqueues a dispatch job. The worker offers the order to the nearest online rider inside the radius. The rider has 30 seconds to accept. A late accept returns `409 OFFER_EXPIRED` and the order moves to the next rider.

### Tracking

`GET /api/orders/:id/track` is an SSE stream. It sends a `snapshot`, then `status` or `location` events with `rider_location` and `eta_seconds`.

Browser `EventSource` can pass `?access_token=<JWT>`.

### Support

`POST /api/support/ask`

```json
{"question":"where is my order?","order_id":"<id>"}
```

The handler always runs these tools against stored order data:

- `get_order_status`
- `get_rider_location`
- `classify_delay_reason`

Answers use those tool results. The service does not invent a status. `GET /api/ops/delays` is admin-only and returns delayed orders with classified reasons.

### Evaluation hooks

- `POST /api/eval/actors` when `ENABLE_EVAL_ACTORS=true`
- `GET /api/riders/:id/offers`
- `POST /api/payments/webhook`

### Docs and health

- `GET /docs`
- `GET /openapi.json`
- `GET /health`

## Example flow

1. Create actors with `POST /api/eval/actors`.
2. Customer `POST /api/orders` with `Idempotency-Key`.
3. Send a signed `payment.succeeded` webhook.
4. Restaurant sets `ACCEPTED`, then `READY`.
5. Rider polls offers and accepts within 30 seconds.
6. Customer opens `GET /api/orders/:id/track`.
7. Rider sets `PICKED_UP`, sends location pings, then `DELIVERED`.

## Deployment

1. Push this repository to GitHub. The public `main` branch must contain the same code you intend to evaluate.
2. In Render, create a Blueprint from [`render.yaml`](render.yaml). That file provisions the web service, PostgreSQL, and Key Value.
3. Set `ADMIN_PASSWORD`. `DATABASE_URL` and `REDIS_URL` are wired from the Blueprint. Keep `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test` and `ENABLE_EVAL_ACTORS=true` for evaluation.
4. Confirm `/health` and `/docs` on the public URL.

The API and dispatch worker run in one process. `START_DISPATCH_WORKER=true` must stay enabled. Free Render web services sleep after idle time, so wake `/health` before an evaluation run.

## Feature status

| Requirement | Status |
|---|---|
| M1 Auth, roles, validation, error format, `/docs` | Done |
| M2 State machine and idempotent order creation | Done |
| M3 Rider locations and 60s offline detection | Done |
| M4 Queue dispatch, 30s offers, capacity, no double assignment | Done |
| M5 SSE tracking with ETA | Done |
| M6 Signed, idempotent payment webhook | Done |
| M7 Grounded support answers and delay classification | Done |
| G1 Dispatch race tests | Done |
| G2 Simulator, 100 riders and 200 orders | Done |
| Bonus batching, surge, rate limiting | Done |

## AI usage log

- Application code, tests, and documentation were written with an AI coding assistant from the Round 2 problem statement and required API contract.
- Runtime support uses tool calls against live order and location data. An LLM is optional and is rejected if its answer omits the stored status.
- No secrets are committed. Evaluation webhook secret is the public test value from the brief.
