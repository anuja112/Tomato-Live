import asyncio
import json

from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import SessionLocal
from app.eta import eta_seconds
from app.geo import get_geo_store
from app.models import Order, User


async def snapshot(db: AsyncSession, order: Order) -> dict:
    restaurant = await db.get(User, order.restaurant_id)
    point = await get_geo_store().get(order.rider_id) if order.rider_id else None
    location = {"lat": point.lat, "lng": point.lng} if point else None
    return {
        "order_id": order.id,
        "status": order.status,
        "rider_id": order.rider_id,
        "rider_location": location,
        "eta_seconds": eta_seconds(order, restaurant, point),
        "payment_status": order.payment_status,
    }


def sse_pack(event: str, data: dict, event_id: int) -> str:
    return f"id: {event_id}\nevent: {event}\ndata: {json.dumps(data)}\n\n"


async def track_order_stream(order_id: str) -> StreamingResponse:
    async def events():
        event_id = 1
        last = None
        idle = 0
        while True:
            async with SessionLocal() as db:
                order = await db.get(Order, order_id)
                if not order:
                    yield sse_pack("error", {"message": "Order not found"}, event_id)
                    return
                current = await snapshot(db, order)
            encoded = json.dumps(current, sort_keys=True)
            if last is None:
                yield sse_pack("snapshot", current, event_id)
                event_id += 1
                last = encoded
            elif encoded != last:
                event_name = "location" if current.get("rider_location") else "status"
                if last and json.loads(last).get("status") != current.get("status"):
                    event_name = "status"
                yield sse_pack(event_name, current, event_id)
                event_id += 1
                last = encoded
                idle = 0
            else:
                idle += 1
                if idle >= 15:
                    yield ": heartbeat\n\n"
                    idle = 0
            if current["status"] in {"DELIVERED", "CANCELLED"}:
                yield sse_pack("status", current, event_id)
                return
            await asyncio.sleep(0.5)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )
