"""
Choosing which volunteers are "nearby" a request.

Coordinates give a real answer, so when a request has them the candidates are
prefiltered with a bounding box (a cheap, index-friendly rectangle) and then
checked with the haversine formula for the true great-circle distance. When a
request has no coordinates the matcher degrades to city, then country, and
finally to nobody - it never falls back to "everyone", because alerting a
volunteer two time zones away is worse than alerting none.
"""

from __future__ import annotations

import logging
import math

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import QuerySet

from accounts.models import Role
from aid.models import RequestForHelp, RequestStatus

logger = logging.getLogger(__name__)

EARTH_RADIUS_KM = 6371.0088


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    """Great-circle distance between two points, in kilometres."""
    phi1, phi2 = math.radians(float(lat1)), math.radians(float(lat2))
    delta_phi = phi2 - phi1
    delta_lambda = math.radians(float(lon2) - float(lon1))
    a = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    )
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def _bounding_box(lat, lon, radius_km) -> tuple[float, float, float, float]:
    """Smallest lat/lon rectangle containing the radius circle."""
    # Both come in as Decimal from the model fields; coerce before any
    # arithmetic, or `lon - lon_delta` raises TypeError on Decimal - float.
    lat = float(lat)
    lon = float(lon)
    lat_delta = math.degrees(radius_km / EARTH_RADIUS_KM)
    cos_lat = math.cos(math.radians(lat))
    if abs(cos_lat) < 1e-9:
        # At the poles a degree of longitude collapses to nothing; sweep all
        # longitudes rather than divide by ~zero.
        lon_delta = 180.0
    else:
        lon_delta = math.degrees(radius_km / (EARTH_RADIUS_KM * cos_lat))
    return lat - lat_delta, lat + lat_delta, lon - lon_delta, lon + lon_delta


def alertable_volunteers() -> QuerySet:
    """
    Volunteers who may legitimately be messaged.

    Verified and opted-in only. `is_verified` keeps unconfirmed sign-ups from
    being used as an amplification vector, and `alerts_opt_in` is the consent
    record that unsolicited-messaging law requires.
    """
    return (
        get_user_model()
        .objects.filter(
            role=Role.VOLUNTEER,
            is_active=True,
            is_verified=True,
            alerts_opt_in=True,
        )
        .exclude(phone_number="")
        .exclude(phone_number__isnull=True)
    )


def find_nearby_volunteers(
    request: RequestForHelp, radius_km: float | None = None
) -> list:
    """Volunteers who should be alerted about `request`. Always a list."""
    radius = getattr(settings, "ALERT_RADIUS_KM", 25) if radius_km is None else radius_km
    base = alertable_volunteers()

    if request.latitude is not None and request.longitude is not None:
        matched = _within_radius(base, request, radius)
        if not matched:
            logger.warning(
                "Request %s has coordinates but no opted-in volunteer within %skm.",
                request.pk,
                radius,
            )
        return matched

    return _by_place(base, request)


def _within_radius(base: QuerySet, request: RequestForHelp, radius_km: float) -> list:
    min_lat, max_lat, min_lon, max_lon = _bounding_box(
        request.latitude, request.longitude, radius_km
    )
    candidates = base.filter(
        latitude__isnull=False,
        longitude__isnull=False,
        latitude__gte=min_lat,
        latitude__lte=max_lat,
        longitude__gte=min_lon,
        longitude__lte=max_lon,
    )
    return [
        volunteer
        for volunteer in candidates
        if haversine_km(
            request.latitude, request.longitude, volunteer.latitude, volunteer.longitude
        )
        <= radius_km
    ]


def _by_place(base: QuerySet, request: RequestForHelp) -> list:
    """Degraded matching for requests with no coordinates."""
    if request.city:
        in_city = list(base.filter(city__iexact=request.city))
        if in_city:
            return in_city
    if request.country:
        return list(base.filter(country__iexact=request.country))
    return []


# ---------------------------------------------------------------------------
# The inverse direction: "what is near this volunteer?"
# ---------------------------------------------------------------------------

def find_nearby_requests(
    volunteer,
    radius_km: float | None = None,
    statuses: tuple[str, ...] = (RequestStatus.OPEN,),
    limit: int = 200,
) -> list[tuple[RequestForHelp, float | None]]:
    """
    Open requests near `volunteer`, as `(request, distance_km)` sorted by
    distance. Distance is `None` on the degraded city/country path, where no
    meaningful distance is known - reporting `0.0` there would be a lie.

    `find_nearby_volunteers` answers "who is near this request?"; this is the
    same computation run the other way, reusing the same bounding box and
    haversine, and it inherits the same rule: **it never falls back to
    everyone.** A volunteer with no usable location gets an empty list rather
    than a map of every open request in the country.
    """
    radius = getattr(settings, "ALERT_RADIUS_KM", 25) if radius_km is None else radius_km
    base = RequestForHelp.objects.filter(status__in=statuses)

    if volunteer.latitude is not None and volunteer.longitude is not None:
        return _requests_within_radius(base, volunteer, radius, limit)

    return [(request, None) for request in _requests_by_place(base, volunteer)][:limit]


def _requests_within_radius(
    base: QuerySet, volunteer, radius_km: float, limit: int
) -> list[tuple[RequestForHelp, float]]:
    min_lat, max_lat, min_lon, max_lon = _bounding_box(
        volunteer.latitude, volunteer.longitude, radius_km
    )
    candidates = base.filter(
        latitude__isnull=False,
        longitude__isnull=False,
        latitude__gte=min_lat,
        latitude__lte=max_lat,
        longitude__gte=min_lon,
        longitude__lte=max_lon,
    ).select_related("requester")

    scored = [
        (
            request,
            haversine_km(
                volunteer.latitude, volunteer.longitude, request.latitude, request.longitude
            ),
        )
        for request in candidates
    ]
    within = [(request, distance) for request, distance in scored if distance <= radius_km]
    within.sort(key=lambda pair: pair[1])
    return within[:limit]


def _requests_by_place(base: QuerySet, volunteer) -> list[RequestForHelp]:
    """Degraded matching for a volunteer with no coordinates."""
    if volunteer.city:
        in_city = list(base.filter(city__iexact=volunteer.city).select_related("requester"))
        if in_city:
            return in_city
    if volunteer.country:
        return list(
            base.filter(country__iexact=volunteer.country).select_related("requester")
        )
    return []
