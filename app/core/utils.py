import math
from datetime import datetime, timezone

EARTH_RADIUS_KM = 6371.0088


def utcnow() -> datetime:
    """Return current UTC timestamp (timezone-aware)."""
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Compute great-circle distance in kilometers between two coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)

    a = math.sin(d_phi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return EARTH_RADIUS_KM * c


def estimate_travel_minutes(distance_km: float, speed_kmh: float = 25.0) -> float:
    """Documented fallback ETA model: straight-line Haversine * 1.25 road factor / urban speed."""
    road_factor = 1.25
    safe_speed = max(speed_kmh, 5.0)
    return max(1.0, (max(distance_km, 0.0) * road_factor / safe_speed) * 60.0)
