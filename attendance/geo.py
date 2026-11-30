from __future__ import annotations

import math
from dataclasses import dataclass

EARTH_RADIUS_M = 6_371_000.0
MAX_POLYGON_RADIUS_M = 100_000.0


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


def _to_unit_vector(lat_deg: float, lon_deg: float) -> tuple[float, float, float]:
    lat_r = math.radians(lat_deg)
    lon_r = math.radians(lon_deg)
    cos_lat = math.cos(lat_r)
    return (cos_lat * math.cos(lon_r), cos_lat * math.sin(lon_r), math.sin(lat_r))


def _dot(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _normalize_ring(points, *, strict_types: bool = True, max_vertices: int | None = None) -> list[list[float]]:
    if not isinstance(points, list) or len(points) < 3 or (max_vertices is not None and len(points) > max_vertices):
        if max_vertices is not None:
            raise ValueError(f'Polygon must be a list of 3 to {max_vertices} [latitude, longitude] points.')
        raise ValueError('Polygon boundary must have at least 3 vertices.')
    ring: list[list[float]] = []
    for item in points:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError('Each polygon vertex must be a [latitude, longitude] pair.')
        lat = _finite_number(item[0], strict_types=strict_types)
        lon = _finite_number(item[1], strict_types=strict_types)
        if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError('Polygon vertex coordinates are invalid.')
        vertex = [lat, lon]
        if not ring or ring[-1] != vertex:
            ring.append(vertex)
    while len(ring) > 1 and ring[-1] == ring[0]:
        ring.pop()
    if len(ring) < 3:
        raise ValueError('Polygon must contain at least 3 distinct vertices.')
    return ring


def _polygon_frame(ring: list[list[float]]):
    """Build a fixed local ENU azimuthal-equidistant tangent frame anchored on the 3D centroid."""
    units = [_to_unit_vector(lat, lon) for lat, lon in ring]
    count = len(units)
    sx = sum(u[0] for u in units) / count
    sy = sum(u[1] for u in units) / count
    sz = sum(u[2] for u in units) / count
    norm = math.sqrt(sx * sx + sy * sy + sz * sz)
    if norm < 1e-9:
        raise ValueError('Polygon vertices are antipodal or have no well-defined centroid.')
    c_u = (sx / norm, sy / norm, sz / norm)
    c_lat = math.degrees(math.asin(max(-1.0, min(1.0, c_u[2]))))
    c_lon = math.degrees(math.atan2(c_u[1], c_u[0]))

    north_ref = (0.0, 0.0, 1.0) if abs(c_u[2]) <= 0.999999 else (1.0, 0.0, 0.0)
    east_raw = _cross(north_ref, c_u)
    east_norm = math.sqrt(_dot(east_raw, east_raw))
    east = (east_raw[0] / east_norm, east_raw[1] / east_norm, east_raw[2] / east_norm)
    north_raw = _cross(c_u, east)
    north_norm = math.sqrt(_dot(north_raw, north_raw))
    north = (north_raw[0] / north_norm, north_raw[1] / north_norm, north_raw[2] / north_norm)

    def project_unit(u: tuple[float, float, float]) -> tuple[float, float]:
        ue = _dot(u, east)
        un = _dot(u, north)
        uc = max(-1.0, min(1.0, _dot(u, c_u)))
        sin_angle = math.hypot(ue, un)
        if sin_angle <= 1e-15:
            return (0.0, 0.0) if uc >= 0.0 else (EARTH_RADIUS_M * math.pi, 0.0)
        angle = math.atan2(sin_angle, uc)
        scale = (EARTH_RADIUS_M * angle) / sin_angle
        return (ue * scale, un * scale)

    def project_point(lat_deg: float, lon_deg: float) -> tuple[float, float]:
        return project_unit(_to_unit_vector(lat_deg, lon_deg))

    projected = [project_unit(u) for u in units]
    poly_radius_m = max(1.0, max(haversine_m(c_lat, c_lon, p_lat, p_lon) for p_lat, p_lon in ring))
    return c_lat, c_lon, poly_radius_m, projected, project_point


def _orient(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _on_segment(a: tuple[float, float], b: tuple[float, float], p: tuple[float, float], eps: float = 1e-9) -> bool:
    return (
        min(a[0], b[0]) - eps <= p[0] <= max(a[0], b[0]) + eps
        and min(a[1], b[1]) - eps <= p[1] <= max(a[1], b[1]) + eps
    )


def _segments_intersect(
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    p4: tuple[float, float],
    eps: float = 1e-9,
) -> bool:
    if (
        max(p1[0], p2[0]) + eps < min(p3[0], p4[0])
        or max(p3[0], p4[0]) + eps < min(p1[0], p2[0])
        or max(p1[1], p2[1]) + eps < min(p3[1], p4[1])
        or max(p3[1], p4[1]) + eps < min(p1[1], p2[1])
    ):
        return False

    len12 = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
    len34 = math.hypot(p4[0] - p3[0], p4[1] - p3[1])
    if len12 <= eps or len34 <= eps:
        return True

    d1 = _orient(p1, p2, p3) / len12
    d2 = _orient(p1, p2, p4) / len12
    d3 = _orient(p3, p4, p1) / len34
    d4 = _orient(p3, p4, p2) / len34

    s1 = 1 if d1 > eps else (-1 if d1 < -eps else 0)
    s2 = 1 if d2 > eps else (-1 if d2 < -eps else 0)
    s3 = 1 if d3 > eps else (-1 if d3 < -eps else 0)
    s4 = 1 if d4 > eps else (-1 if d4 < -eps else 0)

    if s1 * s2 < 0 and s3 * s4 < 0:
        return True
    if s1 == 0 and _on_segment(p1, p2, p3, eps):
        return True
    if s2 == 0 and _on_segment(p1, p2, p4, eps):
        return True
    if s3 == 0 and _on_segment(p3, p4, p1, eps):
        return True
    if s4 == 0 and _on_segment(p3, p4, p2, eps):
        return True
    return False


def _has_self_intersection(projected: list[tuple[float, float]]) -> bool:
    count = len(projected)
    for i in range(count):
        a = projected[i]
        b = projected[(i + 1) % count]
        c = projected[(i + 2) % count]
        v1x, v1y = b[0] - a[0], b[1] - a[1]
        v2x, v2y = c[0] - b[0], c[1] - b[1]
        len1 = math.hypot(v1x, v1y)
        len2 = math.hypot(v2x, v2y)
        if len1 < 1e-6 or len2 < 1e-6:
            return True
        cross = v1x * v2y - v1y * v2x
        dot = v1x * v2x + v1y * v2y
        if abs(cross) <= 1e-9 * len1 * len2 and dot < 0.0:
            return True

    for i in range(count):
        p1 = projected[i]
        p2 = projected[(i + 1) % count]
        for j in range(i + 2, count):
            if i == 0 and j == count - 1:
                continue
            p3 = projected[j]
            p4 = projected[(j + 1) % count]
            if _segments_intersect(p1, p2, p3, p4):
                return True
    return False


def validate_polygon(points) -> tuple[list[list[float]], float, float, float]:
    """Validate a simple polygon ring of [lat, lon] points; return (ring, center_lat, center_lon, radius_m)."""
    ring = _normalize_ring(points, strict_types=True, max_vertices=500)
    c_lat, c_lon, poly_radius_m, projected, _ = _polygon_frame(ring)
    if poly_radius_m > MAX_POLYGON_RADIUS_M:
        raise ValueError(f'Polygon extent exceeds maximum radius of {int(MAX_POLYGON_RADIUS_M)} metres.')
    if _has_self_intersection(projected):
        raise ValueError('Polygon boundary must not self-intersect.')
    area2 = 0.0
    count = len(projected)
    for idx in range(count):
        x1, y1 = projected[idx]
        x2, y2 = projected[(idx + 1) % count]
        area2 += x1 * y2 - x2 * y1
    if abs(area2) * 0.5 < 1.0:
        raise ValueError('Polygon area must be at least 1 square metre.')
    return ring, c_lat, c_lon, poly_radius_m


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

    ring = _normalize_ring(polygon, strict_types=True)
    c_lat, c_lon, poly_radius_m, verts, project_point = _polygon_frame(ring)
    d_center = haversine_m(c_lat, c_lon, lat, lon)
    safety_margin = max(10.0, 0.01 * poly_radius_m)

    if d_center > poly_radius_m + accuracy + safety_margin:
        return GeofenceDecision('OUTSIDE', max(0.0, d_center - poly_radius_m), 'Location is confidently outside the polygon geofence.')
    if d_center > 500_000.0:
        return GeofenceDecision('UNCERTAIN', max(0.0, d_center - poly_radius_m), 'GPS uncertainty overlaps the polygon geofence boundary.')

    px, py = project_point(lat, lon)
    inside = False
    min_edge = float('inf')
    count = len(verts)
    for i in range(count):
        x1, y1 = verts[i]
        x2, y2 = verts[(i + 1) % count]
        edge_dist = _point_to_segment_distance(px, py, x1, y1, x2, y2)
        if edge_dist < min_edge:
            min_edge = edge_dist
        if (y1 > py) != (y2 > py):
            x_intersect = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
            if x_intersect > px:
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
