import json
from datetime import datetime, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import AppError
from app.eta import eta_seconds
from app.geo import get_geo_store
from app.models import Offer, Order, User
from app.orders import can_view, order_to_dict

TOOL_NAMES = ["get_order_status", "get_rider_location", "classify_delay_reason"]


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _minutes_since(value: datetime | None) -> float | None:
    value = _aware(value)
    if not value:
        return None
    return (datetime.now(timezone.utc) - value).total_seconds() / 60


async def resolve_order(db: AsyncSession, user: User, order_id: str | None) -> Order:
    if order_id:
        order = await db.get(Order, order_id)
        if not order or not can_view(user, order):
            raise AppError(404, "ORDER_NOT_FOUND", "Order not found")
        return order
    if user.role == "customer":
        result = await db.execute(
            select(Order).where(Order.customer_id == user.id).order_by(Order.created_at.desc()).limit(1)
        )
        order = result.scalar_one_or_none()
        if not order:
            raise AppError(404, "ORDER_NOT_FOUND", "No orders found")
        return order
    raise AppError(400, "VALIDATION_ERROR", "order_id is required")


async def tool_get_order_status(db: AsyncSession, order: Order) -> dict:
    return {
        "order_id": order.id,
        "status": order.status,
        "payment_status": order.payment_status,
        "rider_id": order.rider_id,
        "total": order.total,
    }


async def tool_get_rider_location(db: AsyncSession, order: Order) -> dict:
    restaurant = await db.get(User, order.restaurant_id)
    if not order.rider_id:
        return {"order_id": order.id, "rider_id": None, "location": None, "eta_seconds": None}
    point = await get_geo_store().get(order.rider_id)
    location = None
    if point:
        location = {"lat": point.lat, "lng": point.lng}
    return {
        "order_id": order.id,
        "rider_id": order.rider_id,
        "location": location,
        "eta_seconds": eta_seconds(order, restaurant, point),
        "online": await get_geo_store().is_online(order.rider_id, get_settings().location_offline_seconds)
        if point
        else False,
    }


async def tool_classify_delay_reason(db: AsyncSession, order: Order) -> dict:
    settings = get_settings()
    evidence = {
        "status": order.status,
        "payment_status": order.payment_status,
        "rider_id": order.rider_id,
    }
    if order.status == "CANCELLED":
        reason = "CANCELLED"
    elif order.status == "DELIVERED":
        reason = "DELIVERED"
    elif order.payment_status != "SUCCEEDED":
        reason = "PAYMENT_PENDING"
    elif order.status == "PLACED":
        reason = "AWAITING_RESTAURANT_ACCEPTANCE"
    elif order.status == "ACCEPTED":
        minutes = _minutes_since(order.accepted_at) or 0
        reason = "PREPARATION_DELAY" if minutes >= 20 else "RESTAURANT_PREPARING"
        evidence["minutes_since_accepted"] = round(minutes, 1)
    elif order.status == "READY" and not order.rider_id:
        pending = await db.execute(select(Offer).where(Offer.order_id == order.id, Offer.status == "PENDING"))
        expired = await db.execute(select(Offer).where(Offer.order_id == order.id, Offer.status == "EXPIRED"))
        evidence["pending_offers"] = len(list(pending.scalars()))
        evidence["expired_offers"] = len(list(expired.scalars()))
        minutes = _minutes_since(order.ready_at) or 0
        evidence["minutes_since_ready"] = round(minutes, 1)
        if evidence["expired_offers"] and not evidence["pending_offers"]:
            reason = "RIDER_OFFERS_EXPIRED"
        elif minutes >= 2:
            reason = "NO_RIDER_AVAILABLE"
        else:
            reason = "WAITING_FOR_RIDER"
    elif order.status == "READY" and order.rider_id:
        online = await get_geo_store().is_online(order.rider_id, settings.location_offline_seconds)
        evidence["rider_online"] = online
        reason = "RIDER_OFFLINE" if not online else "RIDER_TO_RESTAURANT"
    elif order.status == "PICKED_UP":
        online = await get_geo_store().is_online(order.rider_id, settings.location_offline_seconds) if order.rider_id else False
        evidence["rider_online"] = online
        minutes = _minutes_since(order.picked_up_at) or 0
        evidence["minutes_since_pickup"] = round(minutes, 1)
        if not online:
            reason = "RIDER_OFFLINE"
        elif minutes >= 25:
            reason = "IN_TRANSIT_DELAY"
        else:
            reason = "IN_TRANSIT"
    else:
        reason = "UNKNOWN"
    delayed = reason in {
        "PAYMENT_PENDING",
        "PREPARATION_DELAY",
        "NO_RIDER_AVAILABLE",
        "RIDER_OFFERS_EXPIRED",
        "RIDER_OFFLINE",
        "IN_TRANSIT_DELAY",
    }
    return {"order_id": order.id, "reason": reason, "is_delayed": delayed, "evidence": evidence}


async def run_tools(db: AsyncSession, order: Order) -> dict:
    return {
        "get_order_status": await tool_get_order_status(db, order),
        "get_rider_location": await tool_get_rider_location(db, order),
        "classify_delay_reason": await tool_classify_delay_reason(db, order),
    }


def grounded_answer(question: str, tools: dict) -> str:
    status = tools["get_order_status"]
    location = tools["get_rider_location"]
    delay = tools["classify_delay_reason"]
    q = question.lower()
    if "late" in q or "delay" in q or "why" in q:
        return (
            f"Order {status['order_id']} is currently {status['status']}. "
            f"Delay classification: {delay['reason']}. "
            f"Payment status is {status['payment_status']}."
        )
    loc = location.get("location")
    eta = location.get("eta_seconds")
    loc_text = f" Rider location is {loc['lat']}, {loc['lng']}." if loc else " Rider location is not available yet."
    eta_text = f" ETA is {eta} seconds." if eta is not None else ""
    return f"Order {status['order_id']} is currently {status['status']}.{loc_text}{eta_text}"


async def maybe_llm_answer(question: str, tools: dict) -> str | None:
    settings = get_settings()
    if not settings.openai_api_key:
        return None
    payload = {
        "model": settings.openai_model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Answer only from the provided tool results. "
                    "Never invent an order status, location, or delay reason. "
                    "If data is missing, say it is unavailable."
                ),
            },
            {
                "role": "user",
                "content": json.dumps({"question": question, "tool_results": tools}),
            },
        ],
        "temperature": 0,
    }
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            response = await client.post(
                f"{settings.openai_base_url.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {settings.openai_api_key}"},
                json=payload,
            )
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
    except Exception:
        return None
    actual = tools["get_order_status"]["status"]
    if actual not in content:
        return None
    return content.strip()


async def ask(db: AsyncSession, user: User, question: str, order_id: str | None) -> dict:
    if not question or not question.strip():
        raise AppError(400, "VALIDATION_ERROR", "question is required")
    order = await resolve_order(db, user, order_id)
    tools = await run_tools(db, order)
    answer = await maybe_llm_answer(question.strip(), tools)
    source = "llm-tools" if answer else "grounded-tools"
    if not answer:
        answer = grounded_answer(question, tools)
    return {
        "answer": answer,
        "order_id": order.id,
        "status": order.status,
        "delay": tools["classify_delay_reason"],
        "tool_calls": [{"name": name, "result": tools[name]} for name in TOOL_NAMES],
        "source": source,
        "order": order_to_dict(order),
    }


async def list_delays(db: AsyncSession) -> dict:
    result = await db.execute(select(Order).where(Order.status.notin_(["DELIVERED", "CANCELLED"])))
    rows = []
    for order in result.scalars():
        classification = await tool_classify_delay_reason(db, order)
        if classification["is_delayed"]:
            rows.append(classification)
    return {"delays": rows}
