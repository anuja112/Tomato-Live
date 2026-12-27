import os
from pathlib import Path

TEST_DB = Path(__file__).resolve().parent / "test_tomato.db"
if TEST_DB.exists():
    TEST_DB.unlink()

os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{TEST_DB.as_posix()}"
os.environ["REDIS_URL"] = ""
os.environ["JWT_SECRET"] = "test-jwt-secret-value-32bytes-min"
os.environ["PAYMENT_WEBHOOK_SECRET"] = "whsec_aiopen_r2_test"
os.environ["ENABLE_EVAL_ACTORS"] = "true"
os.environ["START_DISPATCH_WORKER"] = "true"
os.environ["DISPATCH_POLL_MS"] = "100"
os.environ["OFFER_TTL_SECONDS"] = "4"
os.environ["LOCATION_OFFLINE_SECONDS"] = "60"
os.environ["ADMIN_EMAIL"] = "admin@tomato.local"
os.environ["ADMIN_PASSWORD"] = "admin-pass-1"
os.environ["OPENAI_API_KEY"] = ""
os.environ["RATE_LIMIT_ENABLED"] = "false"
os.environ["ENABLE_BATCHING"] = "true"
os.environ["ENABLE_SURGE"] = "true"

import hashlib
import hmac
import json
import time

import asyncio

import pytest
from fastapi.testclient import TestClient

from app.db import Base, engine
from app.main import app


async def _reset_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)


@pytest.fixture
def client():
    asyncio.run(_reset_db())
    with TestClient(app) as test_client:
        yield test_client


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def sign_webhook(body: dict, secret: str = "whsec_aiopen_r2_test", timestamp: int | None = None) -> tuple[bytes, str]:
    raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
    ts = int(time.time()) if timestamp is None else timestamp
    digest = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
    return raw, f"t={ts},v1={digest}"


def create_actors(client: TestClient, riders=1, restaurants=1, customers=1, capacity=2):
    response = client.post(
        "/api/eval/actors",
        json={
            "riders": riders,
            "restaurants": restaurants,
            "customers": customers,
            "near": {"lat": 12.9716, "lng": 77.5946},
            "rider_capacity": capacity,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def create_order(client: TestClient, token: str, restaurant_id: str, key: str, total=250):
    response = client.post(
        "/api/orders",
        headers={**auth(token), "Idempotency-Key": key},
        json={
            "restaurant_id": restaurant_id,
            "delivery": {"lat": 12.98, "lng": 77.61},
            "total": total,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def pay(client: TestClient, order_id: str, amount: float, event_id: str):
    raw, signature = sign_webhook(
        {"id": event_id, "type": "payment.succeeded", "data": {"order_id": order_id, "amount": amount}}
    )
    return client.post("/api/payments/webhook", content=raw, headers={"X-Signature": signature, "Content-Type": "application/json"})
