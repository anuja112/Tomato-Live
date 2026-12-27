from app.config import get_settings
from app.geo import RiderPoint, haversine_km
from app.models import Order, User


def eta_seconds(order: Order, restaurant: User | None, rider_point: RiderPoint | None) -> int | None:
    if order.status in {"DELIVERED", "CANCELLED"}:
        return 0
    if rider_point is None:
        return None
    speed = max(get_settings().average_speed_kmh, 1.0)
    if order.status == "PICKED_UP":
        distance = haversine_km(rider_point.lat, rider_point.lng, order.dropoff_lat, order.dropoff_lng)
    else:
        pickup_lat = restaurant.lat if restaurant and restaurant.lat is not None else order.dropoff_lat
        pickup_lng = restaurant.lng if restaurant and restaurant.lng is not None else order.dropoff_lng
        distance = haversine_km(rider_point.lat, rider_point.lng, pickup_lat, pickup_lng)
        distance += haversine_km(pickup_lat, pickup_lng, order.dropoff_lat, order.dropoff_lng)
    hours = distance / speed
    return max(int(hours * 3600), 30)
