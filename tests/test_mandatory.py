import time
from concurrent.futures import ThreadPoolExecutor

from tests.conftest import auth, create_actors, create_order, pay, sign_webhook


def wait_for_offers(client, rider, timeout=4.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        response = client.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider["token"]))
        assert response.status_code == 200, response.text
        offers = response.json()["offers"]
        if offers:
            return offers
        time.sleep(0.1)
    return []


def test_m1_auth_roles_and_error_format(client):
    missing = client.get("/api/orders/does-not-exist")
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "UNAUTHORIZED"

    actors = create_actors(client)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    forbidden = client.post(
        "/api/orders",
        headers={**auth(restaurant["token"]), "Idempotency-Key": "role-check"},
        json={"restaurant_id": restaurant["id"], "delivery": {"lat": 12.9, "lng": 77.6}, "total": 100},
    )
    assert forbidden.status_code == 403
    assert "error" in forbidden.json()

    invalid = client.post(
        "/api/orders",
        headers={**auth(customer["token"]), "Idempotency-Key": "bad-order"},
        json={"restaurant_id": restaurant["id"]},
    )
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "VALIDATION_ERROR"

    docs = client.get("/docs")
    assert docs.status_code == 200
    openapi = client.get("/openapi.json")
    assert openapi.status_code == 200
    paths = openapi.json()["paths"]
    for path in [
        "/api/orders",
        "/api/orders/{order_id}",
        "/api/orders/{order_id}/status",
        "/api/orders/{order_id}/track",
        "/api/riders/{rider_id}/location",
        "/api/riders/{rider_id}/offers/{offer_id}/accept",
        "/api/eval/actors",
        "/api/payments/webhook",
        "/api/support/ask",
    ]:
        assert path in paths


def test_m2_idempotency_and_state_machine(client):
    actors = create_actors(client)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    first = create_order(client, customer["token"], restaurant["id"], "same-key", total=180)
    second = client.post(
        "/api/orders",
        headers={**auth(customer["token"]), "Idempotency-Key": "same-key"},
        json={"restaurant_id": restaurant["id"], "delivery": {"lat": 12.98, "lng": 77.61}, "total": 180},
    )
    assert second.status_code == 201
    assert second.json()["id"] == first["id"]
    conflict = client.post(
        "/api/orders",
        headers={**auth(customer["token"]), "Idempotency-Key": "same-key"},
        json={"restaurant_id": restaurant["id"], "delivery": {"lat": 12.98, "lng": 77.61}, "total": 181},
    )
    assert conflict.status_code == 409

    unpaid = client.post(
        f"/api/orders/{first['id']}/status",
        headers=auth(restaurant["token"]),
        json={"status": "ACCEPTED"},
    )
    assert unpaid.status_code == 402

    paid = pay(client, first["id"], first["total"], "evt-m2")
    assert paid.status_code == 200
    accepted = client.post(
        f"/api/orders/{first['id']}/status",
        headers=auth(restaurant["token"]),
        json={"status": "ACCEPTED"},
    )
    assert accepted.status_code == 200
    illegal = client.post(
        f"/api/orders/{first['id']}/status",
        headers=auth(restaurant["token"]),
        json={"status": "DELIVERED"},
    )
    assert illegal.status_code == 409
    assert illegal.json()["error"]["code"] == "INVALID_STATUS_TRANSITION"


def test_m3_location_and_offline(client):
    actors = create_actors(client, riders=1)
    rider = actors["riders"][0]
    ping = client.post(
        f"/api/riders/{rider['id']}/location",
        headers=auth(rider["token"]),
        json={"lat": 12.9716, "lng": 77.5946},
    )
    assert ping.status_code == 200
    assert ping.json()["online"] is True
    bad = client.post(
        f"/api/riders/{rider['id']}/location",
        headers=auth(actors["customers"][0]["token"]),
        json={"lat": 12.9716, "lng": 77.5946},
    )
    assert bad.status_code == 403


def test_m4_dispatch_accept_capacity_and_timeout(client):
    actors = create_actors(client, riders=2, capacity=1)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    rider_a, rider_b = actors["riders"]

    order = create_order(client, customer["token"], restaurant["id"], "m4-1", total=210)
    assert pay(client, order["id"], order["total"], "evt-m4-1").status_code == 200
    client.post(f"/api/orders/{order['id']}/status", headers=auth(restaurant["token"]), json={"status": "ACCEPTED"})
    ready = client.post(f"/api/orders/{order['id']}/status", headers=auth(restaurant["token"]), json={"status": "READY"})
    assert ready.status_code == 200

    offers_a = wait_for_offers(client, rider_a)
    offers_b = wait_for_offers(client, rider_b, timeout=0.4)
    assert offers_a or offers_b
    winner = rider_a if offers_a else rider_b
    loser = rider_b if offers_a else rider_a
    offer = (offers_a or offers_b)[0]
    accepted = client.post(
        f"/api/riders/{winner['id']}/offers/{offer['offer_id']}/accept",
        headers=auth(winner["token"]),
    )
    assert accepted.status_code == 200
    fetched = client.get(f"/api/orders/{order['id']}", headers=auth(customer["token"]))
    assert fetched.json()["rider_id"] == winner["id"]
    assert fetched.json()["status"] == "READY"

    late_other = client.post(
        f"/api/riders/{loser['id']}/offers/{offer['offer_id']}/accept",
        headers=auth(loser["token"]),
    )
    assert late_other.status_code in {403, 404, 409}

    order2 = create_order(client, customer["token"], restaurant["id"], "m4-2", total=220)
    pay(client, order2["id"], order2["total"], "evt-m4-2")
    client.post(f"/api/orders/{order2['id']}/status", headers=auth(restaurant["token"]), json={"status": "ACCEPTED"})
    client.post(f"/api/orders/{order2['id']}/status", headers=auth(restaurant["token"]), json={"status": "READY"})
    offers_loser = wait_for_offers(client, loser)
    assert offers_loser
    winner_offers = client.get(f"/api/riders/{winner['id']}/offers", headers=auth(winner["token"])).json()["offers"]
    assert winner_offers == []

    timeout_actors = create_actors(client, riders=2, capacity=2)
    t_customer = timeout_actors["customers"][0]
    t_restaurant = timeout_actors["restaurants"][0]
    t_riders = timeout_actors["riders"]
    t_order = create_order(client, t_customer["token"], t_restaurant["id"], "m4-timeout", total=230)
    pay(client, t_order["id"], t_order["total"], "evt-m4-timeout")
    client.post(f"/api/orders/{t_order['id']}/status", headers=auth(t_restaurant["token"]), json={"status": "ACCEPTED"})
    client.post(f"/api/orders/{t_order['id']}/status", headers=auth(t_restaurant["token"]), json={"status": "READY"})
    first_offers = []
    first_rider = None
    deadline = time.time() + 4
    while time.time() < deadline and not first_offers:
        for rider in t_riders:
            offers = client.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider["token"])).json()["offers"]
            if offers:
                first_offers = offers
                first_rider = rider
                break
        time.sleep(0.1)
    assert first_offers and first_rider
    time.sleep(4.4)
    expired = client.post(
        f"/api/riders/{first_rider['id']}/offers/{first_offers[0]['offer_id']}/accept",
        headers=auth(first_rider["token"]),
    )
    assert expired.status_code == 409
    assert expired.json()["error"]["code"] == "OFFER_EXPIRED"


def test_m4_concurrent_accept_assigns_one_rider(client):
    actors = create_actors(client, riders=1, capacity=2)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    rider = actors["riders"][0]
    order = create_order(client, customer["token"], restaurant["id"], "race-1", total=240)
    pay(client, order["id"], order["total"], "evt-race-1")
    client.post(f"/api/orders/{order['id']}/status", headers=auth(restaurant["token"]), json={"status": "ACCEPTED"})
    client.post(f"/api/orders/{order['id']}/status", headers=auth(restaurant["token"]), json={"status": "READY"})
    offers = wait_for_offers(client, rider)
    assert offers

    def accept():
        return client.post(
            f"/api/riders/{rider['id']}/offers/{offers[0]['offer_id']}/accept",
            headers=auth(rider["token"]),
        ).status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        codes = list(pool.map(lambda _: accept(), range(4)))
    assert 200 in codes
    fetched = client.get(f"/api/orders/{order['id']}", headers=auth(customer["token"])).json()
    assert fetched["rider_id"] == rider["id"]


def test_m5_tracking_sse(client):
    actors = create_actors(client)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    rider = actors["riders"][0]
    order = create_order(client, customer["token"], restaurant["id"], "m5-1", total=260)
    pay(client, order["id"], order["total"], "evt-m5-1")
    client.post(f"/api/orders/{order['id']}/status", headers=auth(restaurant["token"]), json={"status": "ACCEPTED"})
    client.post(f"/api/orders/{order['id']}/status", headers=auth(restaurant["token"]), json={"status": "READY"})
    offers = wait_for_offers(client, rider)
    assert offers
    client.post(
        f"/api/riders/{rider['id']}/offers/{offers[0]['offer_id']}/accept",
        headers=auth(rider["token"]),
    )
    with client.stream("GET", f"/api/orders/{order['id']}/track", headers=auth(customer["token"])) as stream:
        assert stream.status_code == 200
        assert "text/event-stream" in stream.headers["content-type"]
        body = ""
        for chunk in stream.iter_text():
            body += chunk
            if "snapshot" in body and "eta_seconds" in body:
                break
        assert "snapshot" in body
        assert order["id"] in body


def test_m6_webhook_signature_and_replay(client):
    actors = create_actors(client)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    order = create_order(client, customer["token"], restaurant["id"], "m6-1", total=275)
    payload = {"id": "evt-m6-1", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 275}}
    raw, signature = sign_webhook(payload)
    forged = client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"X-Signature": "t=1,v1=deadbeef", "Content-Type": "application/json"},
    )
    assert forged.status_code == 401
    stale_raw, stale_sig = sign_webhook(payload, timestamp=int(time.time()) - 3600)
    stale = client.post(
        "/api/payments/webhook",
        content=stale_raw,
        headers={"X-Signature": stale_sig, "Content-Type": "application/json"},
    )
    assert stale.status_code == 401
    ok = client.post("/api/payments/webhook", content=raw, headers={"X-Signature": signature, "Content-Type": "application/json"})
    assert ok.status_code == 200
    replay = client.post(
        "/api/payments/webhook", content=raw, headers={"X-Signature": signature, "Content-Type": "application/json"}
    )
    assert replay.status_code == 200
    assert replay.json()["duplicate"] is True
    fetched = client.get(f"/api/orders/{order['id']}", headers=auth(customer["token"])).json()
    assert fetched["payment_status"] == "SUCCEEDED"
    assert fetched["status"] == "PLACED"


def test_m7_support_is_grounded(client):
    actors = create_actors(client)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    order = create_order(client, customer["token"], restaurant["id"], "m7-1", total=300)
    where = client.post(
        "/api/support/ask",
        headers=auth(customer["token"]),
        json={"question": "where is my order?", "order_id": order["id"]},
    )
    assert where.status_code == 200
    body = where.json()
    assert body["status"] == "PLACED"
    assert "PLACED" in body["answer"]
    names = [call["name"] for call in body["tool_calls"]]
    assert names == ["get_order_status", "get_rider_location", "classify_delay_reason"]
    late = client.post(
        "/api/support/ask",
        headers=auth(customer["token"]),
        json={"question": "why is it late?", "order_id": order["id"]},
    )
    assert late.status_code == 200
    assert late.json()["delay"]["reason"] == "PAYMENT_PENDING"
    stranger = create_actors(client)["customers"][0]
    denied = client.post(
        "/api/support/ask",
        headers=auth(stranger["token"]),
        json={"question": "where is my order?", "order_id": order["id"]},
    )
    assert denied.status_code == 404


def test_full_delivery_flow(client):
    actors = create_actors(client)
    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    rider = actors["riders"][0]
    order = create_order(client, customer["token"], restaurant["id"], "full-1", total=320)
    pay(client, order["id"], order["total"], "evt-full-1")
    client.post(f"/api/orders/{order['id']}/status", headers=auth(restaurant["token"]), json={"status": "ACCEPTED"})
    client.post(f"/api/orders/{order['id']}/status", headers=auth(restaurant["token"]), json={"status": "READY"})
    offers = wait_for_offers(client, rider)
    assert offers
    accepted = client.post(
        f"/api/riders/{rider['id']}/offers/{offers[0]['offer_id']}/accept", headers=auth(rider["token"])
    )
    assert accepted.status_code == 200, accepted.text
    pickup = client.post(
        f"/api/orders/{order['id']}/status", headers=auth(rider["token"]), json={"status": "PICKED_UP"}
    )
    assert pickup.status_code == 200
    client.post(
        f"/api/riders/{rider['id']}/location",
        headers=auth(rider["token"]),
        json={"lat": 12.975, "lng": 77.60},
    )
    delivered = client.post(
        f"/api/orders/{order['id']}/status", headers=auth(rider["token"]), json={"status": "DELIVERED"}
    )
    assert delivered.status_code == 200
    fetched = client.get(f"/api/orders/{order['id']}", headers=auth(customer["token"])).json()
    assert fetched["status"] == "DELIVERED"
    assert fetched["total"] == 320
