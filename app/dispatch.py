import asyncio
import logging
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import SessionLocal
from app.errors import AppError
from app.geo import get_geo_store, haversine_km
from app.models import DispatchJob, Offer, Order, User, utcnow

logger = logging.getLogger("tomato.dispatch")
ACTIVE_JOB_STATUSES = ("PENDING", "PROCESSING")
DISPATCH_RETRY_SECONDS = 2

_assign_guard = threading.Lock()
_worker_started = False
_worker_heartbeat_at = 0.0
_worker_last_error: str | None = None


class _AssignGuard:
    async def __aenter__(self):
        while not _assign_guard.acquire(blocking=False):
            await asyncio.sleep(0.001)
        return self

    async def __aexit__(self, exc_type, exc, tb):
        _assign_guard.release()


def assign_lock() -> _AssignGuard:
    return _AssignGuard()


def worker_health() -> dict:
    settings = get_settings()
    if not settings.start_dispatch_worker:
        return {"dispatch_worker": "disabled", "dispatch_heartbeat_age_s": None, "dispatch_last_error": None}
    age = None if not _worker_heartbeat_at else round(time.time() - _worker_heartbeat_at, 3)
    if not _worker_started:
        state = "stopped"
    elif age is not None and age > 5:
        state = "stale"
    else:
        state = "running"
    return {
        "dispatch_worker": state,
        "dispatch_heartbeat_age_s": age,
        "dispatch_last_error": _worker_last_error,
    }


async def release_reserved(db: AsyncSession, rider_id: str) -> None:
    await db.execute(
        update(User)
        .where(User.id == rider_id, User.reserved_count > 0)
        .values(reserved_count=User.reserved_count - 1)
    )


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


async def _lock_row(db: AsyncSession, model, row_id: str):
    settings = get_settings()
    stmt = select(model).where(model.id == row_id)
    if not settings.is_sqlite:
        stmt = stmt.with_for_update()
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def has_pending_offer(db: AsyncSession, order_id: str) -> bool:
    result = await db.execute(
        select(Offer.id).where(Offer.order_id == order_id, Offer.status == "PENDING").limit(1)
    )
    return result.scalar_one_or_none() is not None


async def collapse_active_jobs(db: AsyncSession, order_id: str) -> DispatchJob | None:
    result = await db.execute(
        select(DispatchJob)
        .where(DispatchJob.order_id == order_id, DispatchJob.status.in_(ACTIVE_JOB_STATUSES))
        .order_by(DispatchJob.created_at, DispatchJob.id)
    )
    jobs = list(result.scalars())
    if not jobs:
        return None
    keeper = jobs[0]
    now = utcnow()
    for extra in jobs[1:]:
        extra.status = "DONE"
        extra.updated_at = now
    return keeper


async def ensure_dispatch_job(db: AsyncSession, order_id: str) -> DispatchJob:
    existing = await collapse_active_jobs(db, order_id)
    if existing:
        return existing
    now = utcnow()
    job = DispatchJob(id=str(uuid.uuid4()), order_id=order_id, status="PENDING", created_at=now, updated_at=now)
    db.add(job)
    return job


async def recover_stale_jobs(db: AsyncSession) -> None:
    settings = get_settings()
    cutoff = utcnow() - timedelta(seconds=max(settings.dispatch_stale_seconds, 1))
    await db.execute(
        update(DispatchJob)
        .where(DispatchJob.status == "PROCESSING", DispatchJob.updated_at <= cutoff)
        .values(status="PENDING", updated_at=utcnow())
    )
    await db.commit()


async def enqueue_ready_orders(db: AsyncSession) -> None:
    ready = await db.execute(select(Order).where(Order.status == "READY", Order.rider_id.is_(None)))
    for order in ready.scalars():
        try:
            if await has_pending_offer(db, order.id):
                await collapse_active_jobs(db, order.id)
                continue
            await ensure_dispatch_job(db, order.id)
        except Exception:
            logger.exception("failed to enqueue dispatch job for order %s", order.id)
    await db.commit()


async def expire_offers(db: AsyncSession) -> None:
    async with assign_lock():
        now = utcnow()
        result = await db.execute(select(Offer).where(Offer.status == "PENDING"))
        expired_orders: set[str] = set()
        for offer in result.scalars():
            if _aware(offer.expires_at) <= now:
                expired = await db.execute(
                    update(Offer).where(Offer.id == offer.id, Offer.status == "PENDING").values(status="EXPIRED")
                )
                if expired.rowcount != 1:
                    continue
                await release_reserved(db, offer.rider_id)
                expired_orders.add(offer.order_id)
        for order_id in expired_orders:
            await ensure_dispatch_job(db, order_id)
        if expired_orders:
            await db.commit()
        else:
            await db.rollback()


async def claim_job(db: AsyncSession) -> DispatchJob | None:
    now = utcnow()
    retry_before = now - timedelta(seconds=DISPATCH_RETRY_SECONDS)
    result = await db.execute(
        select(DispatchJob)
        .where(
            DispatchJob.status == "PENDING",
            or_(DispatchJob.updated_at <= DispatchJob.created_at, DispatchJob.updated_at <= retry_before),
        )
        .order_by(DispatchJob.created_at.desc(), DispatchJob.id.desc())
        .limit(1)
    )
    job = result.scalar_one_or_none()
    if not job:
        return None
    claimed = await db.execute(
        update(DispatchJob)
        .where(DispatchJob.id == job.id, DispatchJob.status == "PENDING")
        .values(status="PROCESSING", updated_at=utcnow())
    )
    if claimed.rowcount != 1:
        await db.rollback()
        return None
    await db.commit()
    await db.refresh(job)
    return job


async def _search_radius(db: AsyncSession) -> float:
    settings = get_settings()
    radius = settings.dispatch_radius_km
    if not settings.enable_surge:
        return radius
    ready_count = await db.scalar(
        select(func.count()).select_from(Order).where(Order.status == "READY", Order.rider_id.is_(None))
    )
    riders = await db.execute(select(User).where(User.role == "rider"))
    store = get_geo_store()
    free_slots = 0
    for rider in riders.scalars():
        if not await store.is_online(rider.id, settings.location_offline_seconds):
            continue
        free_slots += max(rider.capacity - rider.active_count - rider.reserved_count, 0)
    if ready_count and ready_count / max(free_slots, 1) >= settings.surge_ratio:
        return radius * settings.surge_radius_multiplier
    return radius


async def _batch_rider_ids(db: AsyncSession, restaurant: User) -> set[str]:
    settings = get_settings()
    if not settings.enable_batching or restaurant.lat is None or restaurant.lng is None:
        return set()
    active = await db.execute(
        select(Order).where(Order.rider_id.is_not(None), Order.status.in_(["READY", "PICKED_UP"]))
    )
    preferred: set[str] = set()
    for order in active.scalars():
        other = await db.get(User, order.restaurant_id)
        if not other or other.lat is None or other.lng is None or not order.rider_id:
            continue
        if haversine_km(restaurant.lat, restaurant.lng, other.lat, other.lng) <= settings.batch_max_pickup_km:
            preferred.add(order.rider_id)
    return preferred


async def dispatch_order(db: AsyncSession, order_id: str) -> Offer | None:
    settings = get_settings()
    async with assign_lock():
        order = await _lock_row(db, Order, order_id)
        if not order or order.status != "READY" or order.rider_id:
            return None
        if await has_pending_offer(db, order.id):
            return None

        restaurant = await db.get(User, order.restaurant_id)
        if not restaurant or restaurant.lat is None or restaurant.lng is None:
            return None

        skipped = await db.execute(
            select(Offer.rider_id).where(
                Offer.order_id == order.id,
                Offer.status.in_(["EXPIRED", "DECLINED", "CANCELLED"]),
            )
        )
        skipped_ids = set(skipped.scalars())
        radius = await _search_radius(db)
        nearby = await get_geo_store().nearby(
            restaurant.lat,
            restaurant.lng,
            radius,
            settings.location_offline_seconds,
        )
        preferred = await _batch_rider_ids(db, restaurant)
        nearby.sort(key=lambda point: (0 if point.rider_id in preferred else 1, point.distance_km))

        async def offer_to(point) -> Offer | None:
            rider = await _lock_row(db, User, point.rider_id)
            if not rider or rider.role != "rider":
                return None
            reserved = await db.execute(
                update(User)
                .where(
                    User.id == rider.id,
                    User.role == "rider",
                    (User.active_count + User.reserved_count) < User.capacity,
                )
                .values(reserved_count=User.reserved_count + 1)
            )
            if reserved.rowcount != 1:
                return None
            offer = Offer(
                id=str(uuid.uuid4()),
                order_id=order.id,
                rider_id=rider.id,
                status="PENDING",
                expires_at=utcnow() + timedelta(seconds=settings.offer_ttl_seconds),
            )
            db.add(offer)
            await db.commit()
            await db.refresh(offer)
            return offer

        for point in nearby:
            if point.rider_id in skipped_ids:
                continue
            offer = await offer_to(point)
            if offer:
                return offer
        for point in nearby:
            offer = await offer_to(point)
            if offer:
                return offer
        return None


async def _requeue_job(job_id: str) -> None:
    async with SessionLocal() as db:
        await db.execute(
            update(DispatchJob)
            .where(DispatchJob.id == job_id, DispatchJob.status == "PROCESSING")
            .values(status="PENDING", updated_at=utcnow())
        )
        await db.commit()


async def process_jobs_once() -> None:
    settings = get_settings()
    for step_name, step in (
        ("recover_stale_jobs", recover_stale_jobs),
        ("expire_offers", expire_offers),
        ("enqueue_ready_orders", enqueue_ready_orders),
    ):
        try:
            async with SessionLocal() as db:
                await step(db)
        except Exception:
            logger.exception("dispatch worker step failed: %s", step_name)
    processed = 0
    while processed < settings.dispatch_batch_size:
        job_id = None
        try:
            async with SessionLocal() as db:
                job = await claim_job(db)
                if not job:
                    return
                job_id = job.id
                offer = await dispatch_order(db, job.order_id)
                job = await db.get(DispatchJob, job.id)
                order = await db.get(Order, job.order_id) if job else None
                pending = await has_pending_offer(db, order.id) if order else False
                if job:
                    if order is None:
                        job.status = "DONE"
                    else:
                        assigned_or_closed = bool(order.rider_id or order.status != "READY" or pending or offer)
                        job.status = "DONE" if assigned_or_closed else "PENDING"
                    job.updated_at = utcnow()
                    await db.commit()
        except Exception:
            logger.exception("dispatch worker failed while processing job %s", job_id)
            if job_id:
                try:
                    await _requeue_job(job_id)
                except Exception:
                    logger.exception("failed to requeue dispatch job %s", job_id)
        processed += 1


async def list_offers(db: AsyncSession, rider_id: str) -> list[dict]:
    now = utcnow()
    result = await db.execute(
        select(Offer).where(Offer.rider_id == rider_id, Offer.status == "PENDING").order_by(Offer.created_at)
    )
    offers = []
    for offer in result.scalars():
        if _aware(offer.expires_at) <= now:
            continue
        offers.append({"offer_id": offer.id, "order_id": offer.order_id})
    return offers


async def accept_offer(db: AsyncSession, rider: User, rider_id: str, offer_id: str) -> dict:
    if rider.role != "admin" and rider.id != rider_id:
        raise AppError(403, "FORBIDDEN", "Riders can accept only their own offers")
    async with assign_lock():
        offer = await _lock_row(db, Offer, offer_id)
        if not offer or offer.rider_id != rider_id:
            raise AppError(404, "OFFER_NOT_FOUND", "Offer not found")
        if offer.status == "ACCEPTED":
            order = await db.get(Order, offer.order_id)
            return {"offer_id": offer.id, "order_id": offer.order_id, "status": order.status if order else "READY"}
        if offer.status != "PENDING" or _aware(offer.expires_at) <= utcnow():
            if offer.status == "PENDING":
                expired = await db.execute(
                    update(Offer).where(Offer.id == offer.id, Offer.status == "PENDING").values(status="EXPIRED")
                )
                if expired.rowcount == 1:
                    await release_reserved(db, offer.rider_id)
                    await ensure_dispatch_job(db, offer.order_id)
                    await db.commit()
            raise AppError(409, "OFFER_EXPIRED", "Offer is no longer valid")

        order = await _lock_row(db, Order, offer.order_id)
        if not order or order.status != "READY":
            raise AppError(409, "ORDER_NOT_ASSIGNABLE", "Order cannot be assigned")
        if order.rider_id and order.rider_id != rider_id:
            raise AppError(409, "ORDER_ALREADY_ASSIGNED", "Order already assigned to another rider")

        owner = await _lock_row(db, User, rider_id)
        if not owner:
            raise AppError(404, "RIDER_NOT_FOUND", "Rider not found")
        if order.rider_id != rider_id:
            taken = await db.execute(
                update(User)
                .where(User.id == rider_id, User.active_count < User.capacity)
                .values(
                    active_count=User.active_count + 1,
                    reserved_count=case((User.reserved_count > 0, User.reserved_count - 1), else_=0),
                )
            )
            if taken.rowcount != 1:
                raise AppError(409, "CAPACITY_EXCEEDED", "Rider is at capacity")
            order.rider_id = rider_id
            order.assigned_at = utcnow()
            order.updated_at = utcnow()
        offer.status = "ACCEPTED"

        others = await db.execute(
            select(Offer).where(Offer.order_id == order.id, Offer.status == "PENDING", Offer.id != offer.id)
        )
        for other in others.scalars():
            other.status = "CANCELLED"
            await release_reserved(db, other.rider_id)

        await db.commit()
        return {"offer_id": offer.id, "order_id": order.id, "rider_id": rider_id, "status": order.status}


async def worker_loop(stop_event: threading.Event) -> None:
    global _worker_started, _worker_heartbeat_at, _worker_last_error
    settings = get_settings()
    delay = max(settings.dispatch_poll_ms, 50) / 1000
    last_beat_log = 0.0
    _worker_started = True
    _worker_heartbeat_at = time.time()
    logger.warning("dispatch worker started")
    try:
        while not stop_event.is_set():
            _worker_heartbeat_at = time.time()
            if _worker_heartbeat_at - last_beat_log >= 10:
                logger.warning("dispatch worker heartbeat")
                last_beat_log = _worker_heartbeat_at
            try:
                await process_jobs_once()
                _worker_last_error = None
            except Exception as exc:
                _worker_last_error = type(exc).__name__
                logger.exception("dispatch worker iteration failed")
            await asyncio.sleep(delay)
    finally:
        _worker_started = False
        logger.warning("dispatch worker stopped")
