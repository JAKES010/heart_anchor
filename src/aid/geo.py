"""
Coordinate handling for anything that reaches a browser.

`RequestForHelp` stores precise coordinates because matching needs them, but a
precise pin next to a name is a home address. Every coordinate that leaves the
server therefore goes through `fuzz_coordinate()` first, which snaps it to a
~1.1 km grid.

The rounding happens in the view, before the value enters template context, so
a raw `Decimal` coordinate never reaches a template at all - a template that
never receives the precise value cannot accidentally render it.
"""

from __future__ import annotations

from decimal import Decimal

# 2 decimal places of latitude is ~1.1 km. Enough to place a pin in the right
# neighbourhood, too coarse to identify a building.
DISPLAY_PRECISION = 2


def fuzz_coordinate(value: Decimal | float | None) -> float | None:
    """Snap a coordinate to the display grid. `None` passes through."""
    if value is None:
        return None
    return round(float(value), DISPLAY_PRECISION)


def map_point(
    *,
    pk: int,
    kind: str,
    title: str,
    city: str,
    urgency: str,
    latitude,
    longitude,
    distance_km: float | None = None,
    url: str = "",
) -> dict | None:
    """
    Build one marker for the Leaflet payload, or `None` if it has no location.

    Deliberately narrow: no `address_line`, no requester name, no description.
    Those identify a person and stay behind the claim boundary - a volunteer
    sees them only after accepting a task.
    """
    lat = fuzz_coordinate(latitude)
    lon = fuzz_coordinate(longitude)
    if lat is None or lon is None:
        return None

    return {
        "kind": kind,
        "pk": pk,
        "title": title,
        "city": city,
        "urgency": urgency,
        "lat": lat,
        "lon": lon,
        "distance_km": round(distance_km, 1) if distance_km is not None else None,
        "url": url,
    }
