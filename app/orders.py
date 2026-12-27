import hashlib
import json
import uuid
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import AppError
from app.models import DispatchJob, IdempotencyRecord, Offer, Order, User, utcnow

LEGAL = {
    "PLACED": {"ACCEPTED", "CANCELLED"},
    "ACCEPTED": {"READY", "CANCELLED"},
    "READY": {"PICKED_UP", "CANCELLED"},
    "PICKED_UP": {"DELIVERED"},
    "DELIVERED": set(),
    "CANCELLED": set(),
}


def order_to_dict(order: Order) -> dict:
    return {
        "id": order.id,
        "customer_id": order.customer_id,
        "restaurant_id": order.restaurant_id,
        "rider_id": order.rider_id,
        "status": order.status,
        "payment_status": order.payment_status,
        "total": order.total,
        "dropoff": {"lat": order.dropoff_lat, "lng": order.dropoff_lng},
        "items": json.loads(order.items_json or "[]"),
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "updated_at": order.updated_at.isoformat() if order.updated_at else None,
    }


def parse_dropoff(body: dict) -> tuple[float, float]:
    for key in ("dropoff", "delivery", "destination"):
        point = body.get(key)
        if isinstance(point, dict):
            lat = point.get("lat", point.get("latitude"))
            lng = point.get("lng", point.get("longitude"))
            if lat is not None and lng is not None:
                return float(lat), float(lng)
    lat = body.get("delivery_lat", body.get("dropoff_lat", body.get("lat")))
    lng = body.get("delivery_lng", body.get("dropoff_lng", body.get("lng")))
    if lat is None or lng is None:
        raise AppError(400, "VALIDATION_ERROR", "Dropoff coordinates are required")
    return float(lat), float(lng)


def parse_items_and_total(body: dict) -> tuple[list, float]:
    items = body.get("items") or []
    if items and not isinstance(items, list):
        raise AppError(400, "VALIDATION_ERROR", "items must be an array")
    computed = 0.0
    normalized = []
    for item in items:
        if not isinstance(item, dict):
            raise AppError(400, "VALIDATION_ERROR", "Each item must be an object")
        qty = item.get("quantity", item.get("qty", 1))
        price = item.get("unit_price", item.get("price"))
        if qty is None or int(qty) <= 0:
            raise AppError(400, "VALIDATION_ERROR", "Item quantity must be positive")
        if price is None:
            raise AppError(400, "VALIDATION_ERROR", "Item price is required")
        qty_i = int(qty)
        price_f = float(price)
        if price_f < 0:
            raise AppError(400, "VALIDATION_ERROR", "Item price must be non-negative")
        computed += qty_i * price_f
        normalized.append(
            {
                "name": item.get("name") or item.get("item_id") or "item",
                "quantity": qty_i,
                "unit_price": price_f,
            }
        )
    if body.get("total") is not None:
        total = float(body["total"])
    elif normalized:
        total = round(computed, 2)
    else:
        raise AppError(400, "VALIDATION_ERROR", "Provide items or total")
    if total <= 0:
        raise AppError(400, "VALIDATION_ERROR", "total must be positive")
    return normalized, round(total, 2)


def request_hash(payload: dict) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


async def create_order(db: AsyncSession, customer: User, body: dict, idempotency_key: str | None) -> tuple[Order, bool]:
    customer_id = customer.id
    if customer.role != "customer":
        raise AppError(403, "FORBIDDEN", "Only customers can create orders")
    if not idempotency_key or not idempotency_key.strip():
        raise AppError(400, "MISSING_IDEMPOTENCY_KEY", "Idempotency-Key header is required")
    key = idempotency_key.strip()
    if len(key) > 255:
        raise AppError(400, "INVALID_IDEMPOTENCY_KEY", "Idempotency-Key must not exceed 255 characters")

    restaurant_id = body.get("restaurant_id")
    if not restaurant_id:
        raise AppError(400, "VALIDATION_ERROR", "restaurant_id is required")
    restaurant = await db.get(User, restaurant_id)
    if not restaurant or restaurant.role != "restaurant":
        raise AppError(404, "RESTAURANT_NOT_FOUND", "Restaurant not found")

    drop_lat, drop_lng = parse_dropoff(body)
    if not (-90 <= drop_lat <= 90 and -180 <= drop_lng <= 180):
        raise AppError(400, "VALIDATION_ERROR", "Invalid dropoff coordinates")
    items, total = parse_items_and_total(body)
    canonical = {
        "restaurant_id": restaurant_id,
        "items": items,
        "total": total,
        "dropoff": {"lat": drop_lat, "lng": drop_lng},
    }
    digest = request_hash(canonical)

    existing = await db.execute(
        select(IdempotencyRecord).where(
            IdempotencyRecord.customer_id == customer_id,
            IdempotencyRecord.key == key,
        )
    )
    record = existing.scalar_one_or_none()
    if record:
        if record.request_hash != digest:
            raise AppError(409, "IDEMPOTENCY_KEY_REUSED", "Idempotency-Key was reused with a different body")
        order = await db.get(Order, record.order_id)
        if not order:
            raise AppError(409, "IDEMPOTENCY_CONFLICT", "Idempotent order is missing")
        return order, True

    order = Order(
        id=str(uuid.uuid4()),
        customer_id=customer_id,
        restaurant_id=restaurant.id,
        status="PLACED",
        payment_status="PENDING",
        total=total,
        dropoff_lat=drop_lat,
        dropoff_lng=drop_lng,
        items_json=json.dumps(items),
    )
    db.add(order)
    await db.flush()
    db.add(
        IdempotencyRecord(
            id=str(uuid.uuid4()),
            customer_id=customer_id,
            key=key,
            request_hash=digest,
            order_id=order.id,
        )
    )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await db.execute(
            select(IdempotencyRecord).where(
                IdempotencyRecord.customer_id == customer_id,
                IdempotencyRecord.key == key,
            )
        )
        record = existing.scalar_one_or_none()
        if not record:
            raise AppError(409, "IDEMPOTENCY_CONFLICT", "Could not create order")
        if record.request_hash != digest:
            raise AppError(409, "IDEMPOTENCY_KEY_REUSED", "Idempotency-Key was reused with a different body")
        order = await db.get(Order, record.order_id)
        return order, True
    await db.refresh(order)
    return order, False


def can_view(user: User, order: Order) -> bool:
    if user.role == "admin":
        return True
    if user.role == "customer" and order.customer_id == user.id:
        return True
    if user.role == "restaurant" and order.restaurant_id == user.id:
        return True
    if user.role == "rider" and order.rider_id == user.id:
        return True
    return False


async def get_visible_order(db: AsyncSession, user: User, order_id: str) -> Order:
    order = await db.get(Order, order_id)
    if not order or not can_view(user, order):
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")
    return order


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


async def transition_order(db: AsyncSession, user: User, order_id: str, new_status: str) -> Order:
    order = await db.get(Order, order_id)
    if not order:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")
    new_status = (new_status or "").upper()
    if new_status not in LEGAL:
        raise AppError(400, "VALIDATION_ERROR", "Unknown status")
    if new_status == order.status:
        return order
    if new_status not in LEGAL.get(order.status, set()):
        raise AppError(409, "INVALID_STATUS_TRANSITION", f"Cannot move from {order.status} to {new_status}")

    if new_status == "ACCEPTED":
        if user.role not in {"restaurant", "admin"} or (user.role == "restaurant" and order.restaurant_id != user.id):
            raise AppError(403, "FORBIDDEN", "Only the restaurant can accept the order")
        if order.payment_status != "SUCCEEDED":
            raise AppError(402, "PAYMENT_REQUIRED", "Order can be accepted only after payment succeeds")
        order.accepted_at = utcnow()
    elif new_status == "READY":
        if user.role not in {"restaurant", "admin"} or (user.role == "restaurant" and order.restaurant_id != user.id):
            raise AppError(403, "FORBIDDEN", "Only the restaurant can mark the order ready")
        order.ready_at = utcnow()
        db.add(DispatchJob(id=str(uuid.uuid4()), order_id=order.id, status="PENDING"))
    elif new_status == "PICKED_UP":
        if user.role not in {"rider", "admin"} or (user.role == "rider" and order.rider_id != user.id):
            raise AppError(403, "FORBIDDEN", "Only the assigned rider can pick up the order")
        if not order.rider_id:
            raise AppError(409, "RIDER_NOT_ASSIGNED", "Order has no assigned rider")
        order.picked_up_at = utcnow()
    elif new_status == "DELIVERED":
        if user.role not in {"rider", "admin"} or (user.role == "rider" and order.rider_id != user.id):
            raise AppError(403, "FORBIDDEN", "Only the assigned rider can deliver the order")
        order.delivered_at = utcnow()
        if order.rider_id:
            await db.execute(
                update(User)
                .where(User.id == order.rider_id, User.active_count > 0)
                .values(active_count=User.active_count - 1)
            )
    elif new_status == "CANCELLED":
        allowed = user.role == "admin" or (
            user.role == "customer" and order.customer_id == user.id
        ) or (user.role == "restaurant" and order.restaurant_id == user.id)
        if not allowed:
            raise AppError(403, "FORBIDDEN", "You cannot cancel this order")
        order.cancelled_at = utcnow()
        await _release_order_capacity(db, order)

    order.status = new_status
    order.updated_at = utcnow()
    await db.commit()
    await db.refresh(order)
    return order


async def _release_order_capacity(db: AsyncSession, order: Order) -> None:
    pending = await db.execute(select(Offer).where(Offer.order_id == order.id, Offer.status == "PENDING"))
    for offer in pending.scalars():
        offer.status = "CANCELLED"
        await db.execute(
            update(User)
            .where(User.id == offer.rider_id, User.reserved_count > 0)
            .values(reserved_count=User.reserved_count - 1)
        )
    if order.rider_id:
        await db.execute(
            update(User)
            .where(User.id == order.rider_id, User.active_count > 0)
            .values(active_count=User.active_count - 1)
        )
        order.rider_id = None
