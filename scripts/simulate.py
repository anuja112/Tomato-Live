"""Load simulator: default 100 moving riders and 200 orders. Use --orders 300 for the evaluation load."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import time
from collections import Counter

import httpx

NEAR = {"lat": 12.9716, "lng": 77.5946}


def sign(body: dict, secret: str) -> tuple[bytes, str]:
    raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
    ts = int(time.time())
    digest = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
    return raw, f"t={ts},v1={digest}"


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--restaurants", type=int, default=10)
    parser.add_argument("--customers", type=int, default=40)
    parser.add_argument("--capacity", type=int, default=2)
    parser.add_argument("--secret", default="whsec_aiopen_r2_test")
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args()

    timeout = httpx.Timeout(20.0)
    limits = httpx.Limits(max_connections=500, max_keepalive_connections=200)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=timeout, limits=limits) as client:
        actors = (
            await client.post(
                "/api/eval/actors",
                json={
                    "riders": args.riders,
                    "restaurants": args.restaurants,
                    "customers": args.customers,
                    "near": NEAR,
                    "rider_capacity": args.capacity,
                },
            )
        ).json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]
        stop = asyncio.Event()
        assignments: dict[str, str] = {}
        rider_active: Counter[str] = Counter()
        capacity_violations = 0
        double_assignments = 0
        delivered = 0
        failed = 0
        created_ids: set[str] = set()
        lock = asyncio.Lock()

        async def ping_loop():
            step = 0
            while not stop.is_set():
                step += 1
                tasks = []
                for index, rider in enumerate(riders):
                    lat = NEAR["lat"] + ((index % 10) * 0.0003) + (step % 5) * 0.00005
                    lng = NEAR["lng"] + ((index // 10) * 0.0003)
                    tasks.append(
                        client.post(
                            f"/api/riders/{rider['id']}/location",
                            headers={"Authorization": f"Bearer {rider['token']}"},
                            json={"lat": lat, "lng": lng},
                        )
                    )
                await asyncio.gather(*tasks, return_exceptions=True)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=5)
                except asyncio.TimeoutError:
                    continue

        async def rider_loop(rider: dict):
            nonlocal delivered, failed, capacity_violations, double_assignments
            headers = {"Authorization": f"Bearer {rider['token']}"}
            while not stop.is_set():
                offers = (await client.get(f"/api/riders/{rider['id']}/offers", headers=headers)).json().get("offers", [])
                for offer in offers:
                    accepted = await client.post(
                        f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                        headers=headers,
                    )
                    if accepted.status_code != 200:
                        continue
                    order_id = offer["order_id"]
                    if order_id not in created_ids:
                        continue
                    async with lock:
                        previous = assignments.get(order_id)
                        if previous and previous != rider["id"]:
                            double_assignments += 1
                        assignments[order_id] = rider["id"]
                        rider_active[rider["id"]] += 1
                        if rider_active[rider["id"]] > rider["capacity"]:
                            capacity_violations += 1
                    pickup = await client.post(
                        f"/api/orders/{order_id}/status",
                        headers=headers,
                        json={"status": "PICKED_UP"},
                    )
                    deliver = await client.post(
                        f"/api/orders/{order_id}/status",
                        headers=headers,
                        json={"status": "DELIVERED"},
                    )
                    async with lock:
                        rider_active[rider["id"]] = max(rider_active[rider["id"]] - 1, 0)
                        if pickup.status_code == 200 and deliver.status_code == 200:
                            delivered += 1
                        else:
                            failed += 1
                await asyncio.sleep(0.05)

        async def place_order(index: int):
            customer = customers[index % len(customers)]
            restaurant = restaurants[index % len(restaurants)]
            created = await client.post(
                "/api/orders",
                headers={
                    "Authorization": f"Bearer {customer['token']}",
                    "Idempotency-Key": f"sim-{int(time.time())}-{index}",
                },
                json={
                    "restaurant_id": restaurant["id"],
                    "delivery": {"lat": NEAR["lat"] + 0.01, "lng": NEAR["lng"] + 0.01},
                    "total": 150 + (index % 50),
                },
            )
            created.raise_for_status()
            order = created.json()
            async with lock:
                created_ids.add(order["id"])
            raw, signature = sign(
                {
                    "id": f"evt-sim-{order['id']}",
                    "type": "payment.succeeded",
                    "data": {"order_id": order["id"], "amount": order["total"]},
                },
                args.secret,
            )
            pay = await client.post(
                "/api/payments/webhook",
                content=raw,
                headers={"X-Signature": signature, "Content-Type": "application/json"},
            )
            pay.raise_for_status()
            rest_headers = {"Authorization": f"Bearer {restaurant['token']}"}
            for status in ("ACCEPTED", "READY"):
                response = await client.post(
                    f"/api/orders/{order['id']}/status",
                    headers=rest_headers,
                    json={"status": status},
                )
                response.raise_for_status()
            return order["id"]

        started = time.time()
        ping_task = asyncio.create_task(ping_loop())
        rider_tasks = [asyncio.create_task(rider_loop(rider)) for rider in riders]
        order_ids = await asyncio.gather(*[place_order(i) for i in range(args.orders)])
        while time.time() - started < args.timeout and delivered < args.orders:
            await asyncio.sleep(0.25)
        stop.set()
        await ping_task
        for task in rider_tasks:
            task.cancel()
        elapsed = time.time() - started
        unique_assigned = len(assignments)
        print(
            json.dumps(
                {
                    "orders": args.orders,
                    "riders": args.riders,
                    "created": len(order_ids),
                    "delivered": delivered,
                    "failed_transitions": failed,
                    "unique_assignments": unique_assigned,
                    "double_assignments": double_assignments,
                    "capacity_violations": capacity_violations,
                    "elapsed_seconds": round(elapsed, 2),
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    asyncio.run(main())
