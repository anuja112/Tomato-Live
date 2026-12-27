import asyncio
import threading
import uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import SessionLocal, get_db, init_db
from app.deps import get_current_user, require_roles
from app.dispatch import accept_offer, list_offers, worker_health, worker_loop
from app.errors import (
    AppError,
    app_error_handler,
    http_error_handler,
    validation_error_handler,
)
from app.geo import get_geo_store, reset_geo_store
from app.models import User
from app.orders import create_order, get_visible_order, order_to_dict, transition_order
from app.payments import process_webhook, verify_webhook
from app.ratelimit import rate_limit_middleware
from app.security import create_token, hash_password, verify_password
from app.seed import seed_admin
from app.support import ask, list_delays
from app.tracking import track_order_stream
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

stop_event = threading.Event()
worker_task: asyncio.Task | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global worker_task
    await init_db()
    async with SessionLocal() as db:
        await seed_admin(db)
    stop_event.clear()
    if get_settings().start_dispatch_worker:
        worker_task = asyncio.create_task(worker_loop(stop_event))
    yield
    stop_event.set()
    if worker_task:
        await worker_task
    await reset_geo_store()


app = FastAPI(
    title="Tomato Live",
    description="Order dispatch and live tracking backend",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url=None,
)
app.add_exception_handler(AppError, app_error_handler)
app.add_exception_handler(StarletteHTTPException, http_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.middleware("http")(rate_limit_middleware)


EVAL_PASSWORD_HASH = hash_password("eval-actor-unused")


@app.get("/", include_in_schema=False)
async def root():
    return RedirectResponse(url="/docs")


@app.get("/health")
async def health():
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        payload = {"ok": True}
        payload.update(worker_health())
        return payload
    except Exception:
        return JSONResponse(status_code=503, content={"ok": False})


@app.post("/api/auth/register")
async def register(body: dict, db: AsyncSession = Depends(get_db)):
    email = str(body.get("email") or "").strip().lower()
    password = str(body.get("password") or "")
    role = str(body.get("role") or "").strip().lower()
    if not email or "@" not in email:
        raise AppError(400, "VALIDATION_ERROR", "Valid email is required")
    if len(password) < 6:
        raise AppError(400, "VALIDATION_ERROR", "Password must be at least 6 characters")
    if role not in {"customer", "restaurant", "rider"}:
        raise AppError(400, "VALIDATION_ERROR", "role must be customer, restaurant, or rider")
    from app.deps import get_user_by_email

    if await get_user_by_email(db, email):
        raise AppError(409, "EMAIL_TAKEN", "Email is already registered")
    lat = body.get("lat")
    lng = body.get("lng")
    user = User(
        id=str(uuid.uuid4()),
        email=email,
        password_hash=hash_password(password),
        role=role,
        name=str(body.get("name") or ""),
        lat=float(lat) if lat is not None else None,
        lng=float(lng) if lng is not None else None,
        capacity=int(body.get("capacity") or 2),
    )
    db.add(user)
    await db.commit()
    if role == "rider" and user.lat is not None and user.lng is not None:
        await get_geo_store().ping(user.id, user.lat, user.lng)
    return {"id": user.id, "email": user.email, "role": user.role, "token": create_token(user.id, user.role)}


@app.post("/api/auth/login")
async def login(body: dict, db: AsyncSession = Depends(get_db)):
    from app.deps import get_user_by_email

    email = str(body.get("email") or "").strip().lower()
    password = str(body.get("password") or "")
    user = await get_user_by_email(db, email)
    if not user or not verify_password(password, user.password_hash):
        raise AppError(401, "UNAUTHORIZED", "Invalid email or password")
    return {"id": user.id, "email": user.email, "role": user.role, "token": create_token(user.id, user.role)}


@app.get("/api/auth/me")
async def me(user: User = Depends(get_current_user)):
    return {"id": user.id, "email": user.email, "role": user.role, "name": user.name}


@app.post("/api/eval/actors")
async def eval_actors(body: dict, db: AsyncSession = Depends(get_db)):
    if not get_settings().enable_eval_actors:
        raise AppError(404, "NOT_FOUND", "Not found")
    riders_n = int(body.get("riders") or 0)
    restaurants_n = int(body.get("restaurants") or 0)
    customers_n = int(body.get("customers") or 0)
    near = body.get("near") or {}
    if near.get("lat") is None or near.get("lng") is None:
        raise AppError(400, "VALIDATION_ERROR", "near.lat and near.lng are required")
    lat = float(near.get("lat"))
    lng = float(near.get("lng"))
    capacity = int(body.get("rider_capacity") or 2)
    if min(riders_n, restaurants_n, customers_n) < 0:
        raise AppError(400, "VALIDATION_ERROR", "Actor counts must be non-negative")

    async def make_user(role: str, index: int, user_lat: float, user_lng: float, user_capacity: int = 2) -> User:
        user = User(
            id=str(uuid.uuid4()),
            email=f"{role}-{uuid.uuid4()}@eval.tomato.local",
            password_hash=EVAL_PASSWORD_HASH,
            role=role,
            name=f"{role}-{index}",
            lat=user_lat,
            lng=user_lng,
            capacity=user_capacity,
        )
        db.add(user)
        return user

    riders = []
    restaurants = []
    customers = []
    for i in range(riders_n):
        user = await make_user("rider", i, lat + i * 0.0001, lng, capacity)
        riders.append(user)
    for i in range(restaurants_n):
        user = await make_user("restaurant", i, lat, lng + i * 0.0001)
        restaurants.append(user)
    for i in range(customers_n):
        user = await make_user("customer", i, lat, lng)
        customers.append(user)
    await db.commit()
    for rider in riders:
        await get_geo_store().ping(rider.id, rider.lat, rider.lng)
    return {
        "riders": [
            {"id": rider.id, "token": create_token(rider.id, "rider"), "capacity": rider.capacity} for rider in riders
        ],
        "restaurants": [{"id": item.id, "token": create_token(item.id, "restaurant")} for item in restaurants],
        "customers": [{"id": item.id, "token": create_token(item.id, "customer")} for item in customers],
    }


@app.post("/api/orders")
async def post_order(
    body: dict,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    order, _replayed = await create_order(db, user, body, idempotency_key)
    return JSONResponse(status_code=201, content=order_to_dict(order))


@app.get("/api/orders/{order_id}")
async def get_order(order_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    order = await get_visible_order(db, user, order_id)
    return order_to_dict(order)


@app.post("/api/orders/{order_id}/status")
async def post_status(
    order_id: str,
    body: dict,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    status = body.get("status")
    if not status:
        raise AppError(400, "VALIDATION_ERROR", "status is required")
    order = await transition_order(db, user, order_id, str(status))
    return order_to_dict(order)


@app.get("/api/orders/{order_id}/track")
async def track_order(
    order_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    access_token: str | None = Query(default=None),
    token: str | None = Query(default=None),
):
    authorization = request.headers.get("authorization")
    raw = None
    if authorization and authorization.lower().startswith("bearer "):
        raw = authorization.split(" ", 1)[1].strip()
    raw = raw or access_token or token
    if not raw:
        raise AppError(401, "UNAUTHORIZED", "Authorization Bearer token required")
    from app.security import decode_token

    payload = decode_token(raw)
    user = await db.get(User, payload.get("sub"))
    if not user:
        raise AppError(401, "UNAUTHORIZED", "Unknown actor")
    await get_visible_order(db, user, order_id)
    return await track_order_stream(order_id)


@app.post("/api/riders/{rider_id}/location")
async def rider_location(
    rider_id: str,
    body: dict,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if user.role != "admin" and user.id != rider_id:
        raise AppError(403, "FORBIDDEN", "Riders can update only their own location")
    rider = await db.get(User, rider_id)
    if not rider or rider.role != "rider":
        raise AppError(404, "RIDER_NOT_FOUND", "Rider not found")
    lat = body.get("lat", body.get("latitude"))
    lng = body.get("lng", body.get("longitude"))
    if lat is None or lng is None:
        raise AppError(400, "VALIDATION_ERROR", "lat and lng are required")
    lat_f, lng_f = float(lat), float(lng)
    if not (-90 <= lat_f <= 90 and -180 <= lng_f <= 180):
        raise AppError(400, "VALIDATION_ERROR", "Invalid coordinates")
    await get_geo_store().ping(rider_id, lat_f, lng_f)
    return {"rider_id": rider_id, "lat": lat_f, "lng": lng_f, "online": True}


@app.get("/api/riders/{rider_id}/offers")
async def rider_offers(
    rider_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if user.role != "admin" and user.id != rider_id:
        raise AppError(403, "FORBIDDEN", "Riders can view only their own offers")
    return {"offers": await list_offers(db, rider_id)}


@app.post("/api/riders/{rider_id}/offers/{offer_id}/accept")
async def rider_accept(
    rider_id: str,
    offer_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await accept_offer(db, user, rider_id, offer_id)


@app.post("/api/payments/webhook")
async def payments_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    raw = await request.body()
    verify_webhook(request.headers.get("X-Signature") or request.headers.get("x-signature"), raw)
    return await process_webhook(db, raw)


@app.post("/api/support/ask")
async def support_ask(body: dict, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await ask(db, user, str(body.get("question") or ""), body.get("order_id"))


@app.get("/api/ops/delays")
async def ops_delays(user: User = Depends(require_roles("admin")), db: AsyncSession = Depends(get_db)):
    return await list_delays(db)
