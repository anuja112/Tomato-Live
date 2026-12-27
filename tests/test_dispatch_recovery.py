import asyncio
import time
import uuid
from datetime import timedelta

from sqlalchemy import select

from app.config import get_settings
from app.db import SessionLocal
from app.dispatch import process_jobs_once
from app.models import DispatchJob, Offer, User, utcnow
from tests.conftest import auth, create_actors, create_order, pay
from tests.test_mandatory import wait_for_offers


def _ready_order(client, customer, restaurant, key, total=200):
    order = create_order(client, customer["token"], restaurant["id"], key, total=total)
    assert pay(client, order["id"], order["total"], f"evt-{key}").status_code == 200
    client.post(f"/api/orders/{order['id']}/status", headers=auth(restaurant["token"]), json={"status": "ACCEPTED"})
    ready = client.post(f"/api/orders/{order['id']}/status", headers=auth(restaurant["token"]), json={"status": "READY"})
    assert ready.status_code == 200
    return order


async def _insert_job(order_id: str, status: str, age_seconds: int = 0) -> None:
    stamp = utcnow() - timedelta(seconds=age_seconds)
    async with SessionLocal() as db:
        db.add(
            DispatchJob(
                id=str(uuid.uuid4()),
                order_id=order_id,
                status=status,
                created_at=stamp,
                updated_at=stamp,
            )
        )
        await db.commit()


async def _insert_pending_offer(order_id: str, rider_id: str) -> None:
    async with SessionLocal() as db:
        db.add(
            Offer(
                id=str(uuid.uuid4()),
                order_id=order_id,
                rider_id=rider_id,
                status="PENDING",
                expires_at=utcnow() + timedelta(seconds=30),
            )
        )
        await db.commit()


async def _mark_jobs_stale(order_id: str) -> None:
    async with SessionLocal() as db:
        result = await db.execute(select(DispatchJob).where(DispatchJob.order_id == order_id))
        stamp = utcnow() - timedelta(seconds=60)
        for job in result.scalars():
            job.status = "PROCESSING"
            job.updated_at = stamp
        offers = await db.execute(select(Offer).where(Offer.order_id == order_id, Offer.status == "PENDING"))
        for offer in offers.scalars():
            offer.status = "EXPIRED"
            rider = await db.get(User, offer.rider_id)
            if rider and rider.reserved_count > 0:
                rider.reserved_count -= 1
        await db.commit()


def test_duplicate_jobs_do_not_block_unrelated_orders(client):
    actors = create_actors(client, riders=2, capacity=1)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    first = _ready_order(client, customer, restaurant, "dup-job-1", total=201)
    second = _ready_order(client, customer, restaurant, "dup-job-2", total=202)
    asyncio.run(_insert_job(first["id"], "PENDING"))
    asyncio.run(_insert_job(first["id"], "PROCESSING"))
    asyncio.run(_insert_job(second["id"], "PENDING"))
    asyncio.run(process_jobs_once())

    offers_by_rider = {}
    deadline = time.time() + 5
    while time.time() < deadline and len(offers_by_rider) < 2:
        for rider in actors["riders"]:
            offers = client.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider["token"])).json()["offers"]
            if offers:
                offers_by_rider[rider["id"]] = (rider, offers[0])
        time.sleep(0.1)
    assert len(offers_by_rider) == 2

    assigned = []
    for rider, offer in offers_by_rider.values():
        accepted = client.post(
            f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
            headers=auth(rider["token"]),
        )
        assert accepted.status_code == 200
        assigned.append(client.get(f"/api/orders/{offer['order_id']}", headers=auth(customer["token"])).json()["rider_id"])
    assert None not in assigned
    assert len(set(assigned)) == 2


def test_duplicate_pending_offers_do_not_crash_worker(client):
    actors = create_actors(client, riders=2, capacity=2)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    rider_a, rider_b = actors["riders"]
    blocked = _ready_order(client, customer, restaurant, "dup-offer-1", total=211)
    first_offers = wait_for_offers(client, rider_a) or wait_for_offers(client, rider_b)
    assert first_offers
    asyncio.run(_insert_pending_offer(blocked["id"], rider_a["id"]))
    asyncio.run(_insert_pending_offer(blocked["id"], rider_b["id"]))
    healthy = _ready_order(client, customer, restaurant, "dup-offer-2", total=212)
    asyncio.run(process_jobs_once())

    deadline = time.time() + 5
    healthy_offer = None
    winner = None
    while time.time() < deadline and healthy_offer is None:
        for rider in actors["riders"]:
            offers = client.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider["token"])).json()["offers"]
            match = next((item for item in offers if item["order_id"] == healthy["id"]), None)
            if match:
                healthy_offer = match
                winner = rider
                break
        time.sleep(0.1)
    assert healthy_offer and winner
    accepted = client.post(
        f"/api/riders/{winner['id']}/offers/{healthy_offer['offer_id']}/accept",
        headers=auth(winner["token"]),
    )
    assert accepted.status_code == 200
    fetched = client.get(f"/api/orders/{healthy['id']}", headers=auth(customer["token"])).json()
    assert fetched["rider_id"] == winner["id"]


def test_stale_processing_job_is_recovered(client):
    actors = create_actors(client, riders=1, capacity=2)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    rider = actors["riders"][0]
    order = _ready_order(client, customer, restaurant, "stale-job", total=221)
    asyncio.run(_mark_jobs_stale(order["id"]))
    asyncio.run(process_jobs_once())
    offers = wait_for_offers(client, rider, timeout=5)
    assert offers
    accepted = client.post(
        f"/api/riders/{rider['id']}/offers/{offers[0]['offer_id']}/accept",
        headers=auth(rider["token"]),
    )
    assert accepted.status_code == 200
    fetched = client.get(f"/api/orders/{order['id']}", headers=auth(customer["token"])).json()
    assert fetched["rider_id"] == rider["id"]


def test_malformed_job_does_not_stop_queue(client):
    actors = create_actors(client, riders=1, capacity=2)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    rider = actors["riders"][0]
    asyncio.run(_insert_job(str(uuid.uuid4()), "PENDING"))
    order = _ready_order(client, customer, restaurant, "malformed-job", total=231)
    asyncio.run(process_jobs_once())
    offers = wait_for_offers(client, rider, timeout=5)
    assert offers
    assert offers[0]["order_id"] == order["id"]
    accepted = client.post(
        f"/api/riders/{rider['id']}/offers/{offers[0]['offer_id']}/accept",
        headers=auth(rider["token"]),
    )
    assert accepted.status_code == 200


def test_capacity_still_holds_after_duplicate_jobs(client):
    actors = create_actors(client, riders=1, capacity=2)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    rider = actors["riders"][0]
    orders = [_ready_order(client, customer, restaurant, f"dup-cap-{i}", total=240 + i) for i in range(3)]
    for order in orders:
        asyncio.run(_insert_job(order["id"], "PENDING"))
    asyncio.run(process_jobs_once())

    accepted = 0
    seen = set()
    deadline = time.time() + 6
    while time.time() < deadline and accepted < 2:
        offers = client.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider["token"])).json()["offers"]
        for offer in offers:
            if offer["offer_id"] in seen:
                continue
            seen.add(offer["offer_id"])
            response = client.post(
                f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                headers=auth(rider["token"]),
            )
            if response.status_code == 200:
                accepted += 1
        time.sleep(0.1)
    assert accepted == 2
    time.sleep(0.6)
    leftover = client.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider["token"])).json()["offers"]
    assert leftover == []
    assigned = [
        client.get(f"/api/orders/{order['id']}", headers=auth(customer["token"])).json()["rider_id"] for order in orders
    ]
    assert assigned.count(rider["id"]) == 2
    assert assigned.count(None) == 1


def _ready_unassignable_order(client, key, total):
    restaurant = client.post(
        "/api/auth/register",
        json={"email": f"rest-{key}@eval.tomato.local", "password": "eval-pass-1", "role": "restaurant", "name": "No Geo"},
    ).json()
    customer = client.post(
        "/api/auth/register",
        json={"email": f"cust-{key}@eval.tomato.local", "password": "eval-pass-1", "role": "customer", "name": "Backlog"},
    ).json()
    return _ready_order(client, customer, restaurant, key, total=total)


async def _age_jobs(order_ids: list[str], age_seconds: int) -> None:
    stamp = utcnow() - timedelta(seconds=age_seconds)
    async with SessionLocal() as db:
        result = await db.execute(select(DispatchJob).where(DispatchJob.order_id.in_(order_ids)))
        for job in result.scalars():
            job.status = "PENDING"
            job.created_at = stamp
            job.updated_at = stamp
        await db.commit()


def test_old_unassignable_jobs_do_not_block_new_ready_order(client):
    settings = get_settings()
    original_batch = settings.dispatch_batch_size
    settings.dispatch_batch_size = 1
    try:
        blocked = [_ready_unassignable_order(client, f"backlog-{i}", 300 + i) for i in range(3)]
        asyncio.run(_age_jobs([order["id"] for order in blocked], 120))
        actors = create_actors(client, riders=1, capacity=1)
        rider = actors["riders"][0]
        fresh = _ready_order(client, actors["customers"][0], actors["restaurants"][0], "fresh-ready", total=333)
        offers = wait_for_offers(client, rider, timeout=3)
        assert offers
        assert offers[0]["order_id"] == fresh["id"]
        accepted = client.post(
            f"/api/riders/{rider['id']}/offers/{offers[0]['offer_id']}/accept",
            headers=auth(rider["token"]),
        )
        assert accepted.status_code == 200
        fetched = client.get(f"/api/orders/{fresh['id']}", headers=auth(actors["customers"][0]["token"])).json()
        assert fetched["rider_id"] == rider["id"]
    finally:
        settings.dispatch_batch_size = original_batch
