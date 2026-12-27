import math
import time
from dataclasses import dataclass

from app.config import get_settings

GEO_KEY = "riders:geo"
SEEN_KEY = "riders:last_seen"


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    radius = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


@dataclass
class RiderPoint:
    rider_id: str
    lat: float
    lng: float
    last_seen: float
    distance_km: float = 0.0


class MemoryGeoStore:
    def __init__(self) -> None:
        self._points: dict[str, tuple[float, float, float]] = {}

    async def ping(self, rider_id: str, lat: float, lng: float) -> None:
        self._points[rider_id] = (lat, lng, time.time())

    async def get(self, rider_id: str) -> RiderPoint | None:
        row = self._points.get(rider_id)
        if not row:
            return None
        lat, lng, seen = row
        return RiderPoint(rider_id, lat, lng, seen)

    async def nearby(self, lat: float, lng: float, radius_km: float, online_seconds: int) -> list[RiderPoint]:
        now = time.time()
        found: list[RiderPoint] = []
        for rider_id, (rlat, rlng, seen) in self._points.items():
            if now - seen > online_seconds:
                continue
            distance = haversine_km(lat, lng, rlat, rlng)
            if distance <= radius_km:
                found.append(RiderPoint(rider_id, rlat, rlng, seen, distance))
        found.sort(key=lambda item: item.distance_km)
        return found

    async def is_online(self, rider_id: str, online_seconds: int) -> bool:
        point = await self.get(rider_id)
        return bool(point and time.time() - point.last_seen <= online_seconds)

    async def close(self) -> None:
        return None


class RedisGeoStore:
    def __init__(self, url: str) -> None:
        from redis.asyncio import Redis

        self._redis = Redis.from_url(url, decode_responses=True)

    async def ping(self, rider_id: str, lat: float, lng: float) -> None:
        pipe = self._redis.pipeline()
        pipe.geoadd(GEO_KEY, (lng, lat, rider_id))
        pipe.zadd(SEEN_KEY, {rider_id: time.time()})
        await pipe.execute()

    async def get(self, rider_id: str) -> RiderPoint | None:
        pos = await self._redis.geopos(GEO_KEY, rider_id)
        seen = await self._redis.zscore(SEEN_KEY, rider_id)
        if not pos or pos[0] is None or seen is None:
            return None
        lng, lat = pos[0]
        return RiderPoint(rider_id, float(lat), float(lng), float(seen))

    async def nearby(self, lat: float, lng: float, radius_km: float, online_seconds: int) -> list[RiderPoint]:
        rows = await self._redis.geosearch(
            GEO_KEY,
            longitude=lng,
            latitude=lat,
            radius=radius_km,
            unit="km",
            withcoord=True,
            withdist=True,
            sort="ASC",
        )
        if not rows:
            return []
        now = time.time()
        pipe = self._redis.pipeline()
        for row in rows:
            pipe.zscore(SEEN_KEY, row[0])
        seen_values = await pipe.execute()
        found: list[RiderPoint] = []
        for row, seen in zip(rows, seen_values):
            if seen is None or now - float(seen) > online_seconds:
                continue
            rider_id = row[0]
            distance = float(row[1])
            coord = row[2]
            found.append(RiderPoint(rider_id, float(coord[1]), float(coord[0]), float(seen), distance))
        return found

    async def is_online(self, rider_id: str, online_seconds: int) -> bool:
        seen = await self._redis.zscore(SEEN_KEY, rider_id)
        return seen is not None and time.time() - float(seen) <= online_seconds

    async def close(self) -> None:
        await self._redis.aclose()


_store: MemoryGeoStore | RedisGeoStore | None = None


def get_geo_store() -> MemoryGeoStore | RedisGeoStore:
    global _store
    if _store is None:
        settings = get_settings()
        _store = RedisGeoStore(settings.redis_url) if settings.redis_url else MemoryGeoStore()
    return _store


async def reset_geo_store() -> None:
    global _store
    if _store is not None:
        await _store.close()
    _store = None
