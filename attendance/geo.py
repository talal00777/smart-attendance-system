from __future__ import annotations

import math
from dataclasses import dataclass

EARTH_RADIUS_M = 6_371_000.0


@dataclass(frozen=True)
class GeofenceDecision:
    result: str
    distance_m: float | None
    reason: str


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, max(0.0, a))))


def _finite_number(value, *, strict_types: bool = False) -> float | None:
    if strict_types and (isinstance(value, bool) or not isinstance(value, (int, float))):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def validate_polygon(points) -> tuple[list[list[float]], float, float, float]:
    """Validate a simple polygon ring of [lat, lon] points; return (ring, center_lat, center_lon, radius_m)."""
    if not isinstance(points, list) or len(points) < 3 or len(points) > 500:
        raise ValueError('Polygon must be a list of 3 to 500 [latitude, longitude] points.')
    ring: list[list[float]] = []
    for item in points:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError('Each polygon vertex must be a [latitude, longitude] pair.')
        lat = _finite_number(item[0], strict_types=True)
        lon = _finite_number(item[1], strict_types=True)
        if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError('Polygon vertex coordinates are invalid.')
        ring.append([lat, lon])
    if len(ring) >= 4 and ring[0] == ring[-1]:
        ring = ring[:-1]
    if len(ring) < 3:
        raise ValueError('Polygon must contain at least 3 distinct vertices.')
    # Reject zero-area degenerate polygons using signed area in local metres.
    c_lat = sum(p[0] for p in ring) / len(ring)
    c_lon = sum(p[1] for p in ring) / len(ring)
    cos_lat = max(1e-9, math.cos(math.radians(c_lat)))
    projected = [
        (EARTH_RADIUS_M * math.radians(lon - c_lon) * cos_lat, EARTH_RADIUS_M * math.radians(lat - c_lat))
        for lat, lon in ring
    ]
    area2 = 0.0
    for idx, (x1, y1) in enumerate(projected):
        x2, y2 = projected[(idx + 1) % len(projected)]
        area2 += x1 * y2 - x2 * y1
    if abs(area2) * 0.5 < 1.0:
        raise ValueError('Polygon area must be at least 1 square metre.')
    radius = max(1.0, max(haversine_m(c_lat, c_lon, lat, lon) for lat, lon in ring))
    return ring, c_lat, c_lon, radius


def _point_to_segment_distance(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    length_sq = dx * dx + dy * dy
    if length_sq <= 0.0:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / length_sq))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def evaluate_polygon_geofence(
    *,
    latitude,
    longitude,
    accuracy_m,
    polygon,
    max_accuracy_m: float = 1_000.0,
    strict_types: bool = False,
) -> GeofenceDecision:
    """Evaluate one location sample against a polygon with honest uncertainty bands.

    inside and edge_distance >= accuracy  -> confidently inside
    outside and edge_distance > accuracy  -> confidently outside
    otherwise                             -> uncertainty overlaps boundary
    """
    lat = _finite_number(latitude, strict_types=strict_types)
    lon = _finite_number(longitude, strict_types=strict_types)
    accuracy = _finite_number(accuracy_m, strict_types=strict_types)
    limit = _finite_number(max_accuracy_m)

    if None in (lat, lon, accuracy, limit):
        return GeofenceDecision('UNAVAILABLE', None, 'Location data is missing or non-numeric.')
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return GeofenceDecision('UNAVAILABLE', None, 'Location coordinates are outside valid ranges.')
    if accuracy <= 0 or limit <= 0 or accuracy > limit:
        return GeofenceDecision('UNAVAILABLE', None, 'Reported GPS accuracy is unusable.')
    if not isinstance(polygon, list) or len(polygon) < 3:
        raise ValueError('Polygon boundary must have at least 3 vertices.')

    cos_lat = max(1e-9, math.cos(math.radians(lat)))
    # Project polygon vertices to local tangent plane in metres centred on the sample (0, 0).
    verts = []
    for p_lat, p_lon in polygon:
        dlon = ((p_lon - lon + 180.0) % 360.0) - 180.0
        verts.append((EARTH_RADIUS_M * math.radians(dlon) * cos_lat, EARTH_RADIUS_M * math.radians(p_lat - lat)))

    inside = False
    min_edge = float('inf')
    count = len(verts)
    for i in range(count):
        x1, y1 = verts[i]
        x2, y2 = verts[(i + 1) % count]
        edge_dist = _point_to_segment_distance(0.0, 0.0, x1, y1, x2, y2)
        if edge_dist < min_edge:
            min_edge = edge_dist
        if (y1 > 0.0) != (y2 > 0.0):
            x_intersect = x1 + (0.0 - y1) * (x2 - x1) / (y2 - y1)
            if x_intersect > 0.0:
                inside = not inside

    if inside and min_edge >= accuracy:
        return GeofenceDecision('INSIDE', min_edge, 'Location is confidently inside the polygon geofence.')
    if (not inside) and min_edge > accuracy:
        return GeofenceDecision('OUTSIDE', min_edge, 'Location is confidently outside the polygon geofence.')
    return GeofenceDecision('UNCERTAIN', min_edge, 'GPS uncertainty overlaps the polygon geofence boundary.')


def evaluate_geofence(
    *,
    latitude,
    longitude,
    accuracy_m,
    center_lat,
    center_lon,
    radius_m,
    max_accuracy_m: float = 1_000.0,
    strict_types: bool = False,
) -> GeofenceDecision:
    """Evaluate one location sample without persisting raw coordinates.

    d + a <= r  -> confidently inside
    d - a > r   -> confidently outside
    otherwise   -> uncertainty overlaps boundary
    """
    lat = _finite_number(latitude, strict_types=strict_types)
    lon = _finite_number(longitude, strict_types=strict_types)
    accuracy = _finite_number(accuracy_m, strict_types=strict_types)
    c_lat = _finite_number(center_lat)
    c_lon = _finite_number(center_lon)
    radius = _finite_number(radius_m)
    limit = _finite_number(max_accuracy_m)

    if None in (lat, lon, accuracy, c_lat, c_lon, radius, limit):
        return GeofenceDecision('UNAVAILABLE', None, 'Location data is missing or non-numeric.')
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return GeofenceDecision('UNAVAILABLE', None, 'Location coordinates are outside valid ranges.')
    if accuracy <= 0 or limit <= 0 or accuracy > limit:
        return GeofenceDecision('UNAVAILABLE', None, 'Reported GPS accuracy is unusable.')
    if radius <= 0:
        raise ValueError('Geofence radius must be positive.')

    distance = haversine_m(c_lat, c_lon, lat, lon)
    if distance + accuracy <= radius:
        return GeofenceDecision('INSIDE', distance, 'Location is confidently inside the geofence.')
    if distance - accuracy > radius:
        return GeofenceDecision('OUTSIDE', distance, 'Location is confidently outside the geofence.')
    return GeofenceDecision('UNCERTAIN', distance, 'GPS uncertainty overlaps the geofence boundary.')
