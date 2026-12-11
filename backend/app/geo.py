"""Distance helpers. Pure functions so they can be tested without a database."""

from __future__ import annotations

import math

EARTH_RADIUS_M = 6_371_008.8


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = p2 - p1
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(dlambda / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def bbox(lat: float, lon: float, radius_m: float) -> tuple[float, float, float, float]:
    """Latitude/longitude box that fully contains the radius circle.

    Used as a cheap prefilter so Postgres can use a plain btree index on
    (lat, lon) before it does any trigonometry.
    """
    dlat = math.degrees(radius_m / EARTH_RADIUS_M)
    cos_lat = max(math.cos(math.radians(lat)), 1e-6)
    dlon = math.degrees(radius_m / (EARTH_RADIUS_M * cos_lat))
    return (lat - dlat, lat + dlat, lon - dlon, lon + dlon)


VEHICLE_RANK = {"bike": 1, "scooter": 2, "car": 3}


def vehicle_rank(vehicle: str) -> int:
    return VEHICLE_RANK.get(vehicle, 1)
