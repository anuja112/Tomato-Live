import time
from concurrent.futures import ThreadPoolExecutor

from tests.conftest import auth, create_actors, create_order, pay
from tests.test_mandatory import wait_for_offers


def _ready_order(client, customer, restaurant, key, total=200):
    order = create_order(client, customer["token"], restaurant["id"], key, total=total)
    assert pay(client, order["id"], order["total"], f"evt-{key}").status_code == 200
    client.post(f"/api/orders/{order['id']}/status", headers=auth(restaurant["token"]), json={"status": "ACCEPTED"})
    ready = client.post(f"/api/orders/{order['id']}/status", headers=auth(restaurant["token"]), json={"status": "READY"})
    assert ready.status_code == 200
    return order


def test_g1_parallel_orders_assign_distinct_riders(client):
    actors = create_actors(client, riders=2, capacity=1)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    orders = [_ready_order(client, customer, restaurant, f"g1-par-{i}", total=200 + i) for i in range(2)]

    offers_by_rider = {}
    deadline = time.time() + 5
    while time.time() < deadline and len(offers_by_rider) < 2:
        for rider in actors["riders"]:
            offers = client.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider["token"])).json()["offers"]
            if offers:
                offers_by_rider[rider["id"]] = (rider, offers[0])
        time.sleep(0.1)
    assert len(offers_by_rider) == 2
    assigned_orders = {item[1]["order_id"] for item in offers_by_rider.values()}
    assert assigned_orders == {orders[0]["id"], orders[1]["id"]}

    def accept(pair):
        rider, offer = pair
        return client.post(
            f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
            headers=auth(rider["token"]),
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(accept, offers_by_rider.values()))
    assert codes.count(200) == 2
    fetched = [client.get(f"/api/orders/{order['id']}", headers=auth(customer["token"])).json() for order in orders]
    rider_ids = [row["rider_id"] for row in fetched]
    assert None not in rider_ids
    assert len(set(rider_ids)) == 2


def test_g1_capacity_two_blocks_third_offer(client):
    actors = create_actors(client, riders=1, capacity=2)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    rider = actors["riders"][0]
    orders = [_ready_order(client, customer, restaurant, f"g1-cap-{i}", total=210 + i) for i in range(3)]
    accepted = 0
    deadline = time.time() + 6
    seen = set()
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


def test_g1_late_accept_does_not_assign(client):
    actors = create_actors(client, riders=1, capacity=2)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    rider = actors["riders"][0]
    order = _ready_order(client, customer, restaurant, "g1-late", total=240)
    offers = wait_for_offers(client, rider)
    assert offers
    time.sleep(4.4)
    late = client.post(
        f"/api/riders/{rider['id']}/offers/{offers[0]['offer_id']}/accept",
        headers=auth(rider["token"]),
    )
    assert late.status_code == 409
    fetched = client.get(f"/api/orders/{order['id']}", headers=auth(customer["token"])).json()
    assert fetched["rider_id"] is None
