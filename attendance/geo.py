from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class GeofenceDecision:
    result: str
    distance_m: float | None
    reason: str


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in metres."""
    radius = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def _finite_number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def evaluate_geofence(*, latitude, longitude, accuracy_m, center_lat, center_lon, radius_m) -> GeofenceDecision:
    """Evaluate one location sample without persisting raw coordinates.

    d + a <= r  -> confidently inside
    d - a > r   -> confidently outside
    otherwise   -> uncertainty overlaps boundary
    """
    lat = _finite_number(latitude)
    lon = _finite_number(longitude)
    accuracy = _finite_number(accuracy_m)
    c_lat = _finite_number(center_lat)
    c_lon = _finite_number(center_lon)
    radius = _finite_number(radius_m)

    if None in (lat, lon, accuracy, c_lat, c_lon, radius):
        return GeofenceDecision('UNAVAILABLE', None, 'Location data is missing or non-numeric.')
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return GeofenceDecision('UNAVAILABLE', None, 'Location coordinates are outside valid ranges.')
    if accuracy <= 0 or accuracy > 1_000:
        return GeofenceDecision('UNAVAILABLE', None, 'Reported GPS accuracy is unusable.')
    if radius <= 0:
        raise ValueError('Geofence radius must be positive.')

    distance = haversine_m(c_lat, c_lon, lat, lon)
    if distance + accuracy <= radius:
        return GeofenceDecision('INSIDE', distance, 'Location is confidently inside the geofence.')
    if distance - accuracy > radius:
        return GeofenceDecision('OUTSIDE', distance, 'Location is confidently outside the geofence.')
    return GeofenceDecision('UNCERTAIN', distance, 'GPS uncertainty overlaps the geofence boundary.')
