# Architecture

Tomato Live is one deployable FastAPI service. HTTP handlers write durable state. A background worker consumes a database-backed dispatch queue. Rider coordinates live in Redis GEO when `REDIS_URL` is set.

```mermaid
flowchart LR
    Client[Clients and evaluators] --> API[FastAPI]
    API --> DB[(PostgreSQL or SQLite)]
    API --> GEO[(Redis GEO or in-process store)]
    API -->|READY enqueues job| Queue[dispatch_jobs]
    Queue --> Worker[Dispatch worker]
    Worker --> GEO
    Worker --> DB
    API --> SSE[SSE tracking]
    Support[POST /api/support/ask] --> Tools[Read-only tools]
    Tools --> DB
    Tools --> GEO
```

## Modules

| Module | Responsibility |
|---|---|
| `app/main.py` | HTTP routes, auth wiring, lifespan worker |
| `app/orders.py` | Idempotent creation and state machine |
| `app/payments.py` | HMAC verification and event deduplication |
| `app/geo.py` | Location writes and nearest-rider search |
| `app/dispatch.py` | Queue worker, offers, accept, capacity |
| `app/tracking.py` | SSE snapshots, location, ETA |
| `app/support.py` | Grounded tool calls and delay classification |

## Data model

- `users`: role, password hash, restaurant/rider coordinates, rider `capacity`, `active_count`, `reserved_count`
- `orders`: customer, restaurant, optional rider, status, payment status, total, dropoff
- `idempotency_records`: unique `(customer_id, key)` plus request hash
- `offers`: one pending offer at a time per order, 30 second expiry
- `dispatch_jobs`: durable queue rows created in the READY transaction
- `payment_events`: unique webhook event ids

## Request flow

1. Customer creates an order in `PLACED` with payment `PENDING`.
2. The payment webhook verifies `X-Signature` over the raw body and marks payment `SUCCEEDED`.
3. The restaurant moves the order to `ACCEPTED`, then `READY`. READY inserts a `dispatch_jobs` row and returns. Assignment does not run in that request.
4. The worker finds the nearest online rider with spare capacity and creates a reserved offer.
5. Accepting the offer sets `orders.rider_id` while status stays `READY`.
6. The assigned rider marks `PICKED_UP` and `DELIVERED`. Delivery releases capacity.

## Concurrency

Double assignment is prevented by:

- one process-wide assignment lock around offer creation, expiry, and accept
- PostgreSQL `SELECT FOR UPDATE` on the order, offer, and rider rows
- atomic SQL updates for `reserved_count` and `active_count`, so a rider cannot exceed capacity
- at most one `PENDING` offer per order
- accept checking that `orders.rider_id` is empty
- capacity counters: `active_count + reserved_count <= capacity`
- batching prefers a rider who already has a nearby active pickup and spare capacity
- surge expands the search radius when READY demand exceeds free slots on currently online riders

A rider accepting after 30 seconds gets `409 OFFER_EXPIRED`. The reservation is released and a new job offers the next rider.

Location writes go to Redis GEO plus a last-seen sorted set. The HTTP ping path does not write PostgreSQL. Dispatch ignores riders silent for 60 seconds.

## Tracking and ETA

SSE sends the current snapshot, then emits when status or rider coordinates change. ETA is haversine distance divided by `AVERAGE_SPEED_KMH`. Before pickup the path is rider → restaurant → dropoff. After pickup it is rider → dropoff.

## Trade-offs

- SQLite and the in-process GEO store keep local tests simple. Deployment should use PostgreSQL and Redis.
- The assignment lock is process-local and is paired with PostgreSQL row locks. This matches the required single deployable.
- SSE subscribers are served by the same process that stores order state.
- Support can call an OpenAI-compatible model, but tool results remain the source of truth. If the model answer omits the stored status, the service falls back to a grounded template.
