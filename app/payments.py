import hashlib
import hmac
import json
import time

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import AppError
from app.models import Order, PaymentEvent, utcnow


def parse_signature(header: str | None) -> tuple[int, str]:
    if not header:
        raise AppError(401, "INVALID_SIGNATURE", "X-Signature header is required")
    parts = {}
    for item in header.split(","):
        if "=" not in item:
            raise AppError(401, "INVALID_SIGNATURE", "Malformed X-Signature header")
        key, value = item.split("=", 1)
        parts[key.strip()] = value.strip()
    if "t" not in parts or "v1" not in parts:
        raise AppError(401, "INVALID_SIGNATURE", "Malformed X-Signature header")
    try:
        timestamp = int(parts["t"])
    except ValueError as exc:
        raise AppError(401, "INVALID_SIGNATURE", "Invalid signature timestamp") from exc
    return timestamp, parts["v1"]


def expected_signature(secret: str, timestamp: int, raw_body: bytes) -> str:
    signed = f"{timestamp}.".encode("utf-8") + raw_body
    return hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()


def verify_webhook(header: str | None, raw_body: bytes) -> None:
    settings = get_settings()
    timestamp, provided = parse_signature(header)
    now = int(time.time())
    if abs(now - timestamp) > settings.webhook_tolerance_seconds:
        raise AppError(401, "INVALID_SIGNATURE", "Signature timestamp is outside the tolerance window")
    expected = expected_signature(settings.payment_webhook_secret, timestamp, raw_body)
    if not hmac.compare_digest(expected, provided):
        raise AppError(401, "INVALID_SIGNATURE", "Webhook signature verification failed")


async def process_webhook(db: AsyncSession, raw_body: bytes) -> dict:
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppError(400, "VALIDATION_ERROR", "Webhook body must be JSON") from exc

    event_id = payload.get("id")
    event_type = payload.get("type")
    data = payload.get("data") or {}
    order_id = data.get("order_id")
    amount = data.get("amount")
    if not event_id or not event_type or not order_id or amount is None:
        raise AppError(400, "VALIDATION_ERROR", "Webhook payload is missing required fields")

    existing = await db.get(PaymentEvent, str(event_id))
    if existing:
        return {"received": True, "duplicate": True, "order_id": existing.order_id}

    if event_type != "payment.succeeded":
        db.add(
            PaymentEvent(
                id=str(event_id),
                order_id=str(order_id),
                event_type=str(event_type),
                amount=float(amount),
            )
        )
        await db.commit()
        return {"received": True, "duplicate": False, "ignored": True}

    order = await db.get(Order, str(order_id))
    if not order:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")
    if abs(float(amount) - float(order.total)) > 0.001:
        raise AppError(422, "AMOUNT_MISMATCH", "Payment amount does not match order total")

    db.add(
        PaymentEvent(
            id=str(event_id),
            order_id=order.id,
            event_type=event_type,
            amount=float(amount),
        )
    )
    if order.payment_status != "SUCCEEDED":
        order.payment_status = "SUCCEEDED"
        order.updated_at = utcnow()
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return {"received": True, "duplicate": True, "order_id": str(order_id)}
    return {
        "received": True,
        "duplicate": False,
        "order_id": order.id,
        "payment_status": order.payment_status,
        "status": order.status,
    }
