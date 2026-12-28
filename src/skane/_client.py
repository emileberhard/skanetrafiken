from __future__ import annotations

import re
import unicodedata
from concurrent.futures import FIRST_EXCEPTION, wait
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from skane import _wire
from skane._errors import UnresolvedPlaceError, UsageError
from skane._models import (
    STOCKHOLM,
    ArriveBy,
    DepartAt,
    Leg,
    Place,
    PlaceRef,
    StopTime,
    Timing,
    Trip,
    Trips,
    VehicleStop,
    VehicleTrip,
)

if TYPE_CHECKING:
    from skane import _schema


@dataclass(frozen=True, slots=True)
class _Endpoint:
    point: _wire.StopArea | _wire.Location
    name: str | None


def _public_id(point: _wire.StopArea | _wire.Location) -> str:
    match point:
        case _wire.StopArea(id):
            return id
        case _wire.Location(lat, lon):
            return f"{lat},{lon}"


def _point(type: str, id: str, lat: float, lon: float) -> _wire.StopArea | _wire.Location:
    return _wire.StopArea(id) if type == "STOP_AREA" else _wire.Location(lat, lon)


def _text(value: str, name: str) -> str:
    text = unicodedata.normalize("NFC", value).strip()
    if not text:
        raise UsageError(f"{name} must not be empty.")
    try:
        text.encode()
    except UnicodeEncodeError:
        raise UsageError(f"{name} {value!r} is not valid Unicode text.") from None
    return text


def stops(query: str) -> tuple[Place, ...]:
    return _stops(_text(query, "Place"), _wire.new_deadline())


def _stops(query: str, deadline: float) -> tuple[Place, ...]:
    return tuple(
        Place(
            _public_id(_point(p.type, p.id2, p.lat, p.lon)),
            p.name,
            p.type,
            p.area,
            p.lat,
            p.lon,
        )
        for p in _wire.points(query, deadline)
    )


def _resolve(query: str | Place, deadline: float) -> _Endpoint:
    if isinstance(query, Place):
        return _Endpoint(_point(query.type, query.id, query.lat, query.lon), query.name)
    query = _text(query, "Place")
    if re.fullmatch(r"\d+", query):
        return _Endpoint(_wire.StopArea(query), None)
    match = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*", query)
    if match:
        lat, lon = map(float, match.groups())
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise UsageError(f"Invalid coordinates {query!r}.")
        return _Endpoint(_wire.Location(lat, lon), None)
    candidates = _stops(query, deadline)
    exact = [p for p in candidates if p.name.casefold() == query.casefold()]
    if len(exact) != 1:
        raise UnresolvedPlaceError(query, candidates)
    return _resolve(exact[0], deadline)


def _timing(
    scheduled: datetime, deviation: int | None, omitted: bool, passed: bool | None
) -> Timing:
    delay = None if omitted else deviation
    expected = None if delay is None else scheduled + timedelta(minutes=delay)
    return Timing(
        scheduled.astimezone(STOCKHOLM),
        expected.astimezone(STOCKHOLM) if expected else None,
        delay,
        omitted,
        passed,
    )


def _stop_time(stop: _schema.StopTime) -> StopTime:
    timing = _timing(stop.time, stop.deviation, stop.timeOmitted, None)
    return StopTime(
        id=stop.id2,
        name=stop.name,
        platform=stop.pos,
        scheduled_platform=stop.scheduledPos,
        scheduled=timing.scheduled,
        expected=timing.expected,
        delay_minutes=timing.delay_minutes,
        time_omitted=timing.time_omitted,
    )


def _leg(link: _schema.Link) -> Leg:
    line = link.line
    mode = "train" if line.type.lower().startswith("train") else line.type.lower()
    return Leg(
        id=link.id,
        mode=mode,
        name=line.name,
        line=line.no,
        towards=re.sub(r"^mot\s+", "", line.towards or "", flags=re.IGNORECASE) or None,
        cancelled=link.canceled,
        notices=tuple(n.text for n in link.deviations),
        origin=_stop_time(link.origin),
        destination=_stop_time(link.destination),
        distance_meters=line.distance,
    )


def _trip(journey: _schema.Journey) -> Trip:
    legs = tuple(_leg(link) for link in journey.routeLinks)
    origin, destination = legs[0].origin, legs[-1].destination
    return Trip(
        departure=origin.expected or origin.scheduled,
        arrival=destination.expected or destination.scheduled,
        changes=journey.noOfChanges,
        notices=tuple(tag.text for tag in journey.deviationTags),
        legs=legs,
    )


def _runs_only(trip: Trip, line: str) -> bool:
    transit = [leg for leg in trip.legs if leg.mode != "walk"]
    return bool(transit) and all(leg.line == line for leg in transit)


def trips(
    origin: str | Place,
    destination: str | Place,
    when: DepartAt | ArriveBy | None = None,
    *,
    line: str | None = None,
    count: int = 5,
) -> Trips:
    deadline = _wire.new_deadline()
    if count < 1:
        raise UsageError("count must be at least 1.")
    if line is not None:
        line = _text(line, "line")
    lookups = [
        _wire.in_background(lambda q=q: _resolve(q, deadline)) for q in (origin, destination)
    ]
    done, _ = wait(lookups, return_when=FIRST_EXCEPTION)
    for lookup in lookups:
        if lookup in done:
            lookup.result()
    start, end = (lookup.result() for lookup in lookups)
    arrive_by = isinstance(when, ArriveBy)
    search = _wire.JourneySearch(start.point, end.point, when.time if when else None, arrive_by)
    boundary = when.time.astimezone(UTC) if when else datetime.now(UTC)
    found: dict[tuple[tuple[str | None, float], ...], Trip] = {}
    for page in _wire.journey_pages(search, deadline):
        for trip in map(_trip, page):
            if line and not _runs_only(trip, line):
                continue
            if trip.arrival > boundary if arrive_by else trip.departure < boundary:
                continue
            key = tuple((leg.id, leg.origin.scheduled.timestamp()) for leg in trip.legs)
            found.setdefault(key, trip)
        if len(found) >= count:
            break
    ordered = sorted(found.values(), key=lambda trip: trip.departure.timestamp())
    kept = ordered[-count:] if arrive_by else ordered[:count]
    first = kept[0] if kept else None
    return Trips(
        _place_ref(start, first.legs[0].origin if first else None),
        _place_ref(end, first.legs[-1].destination if first else None),
        tuple(kept),
    )


def _place_ref(end: _Endpoint, stop: StopTime | None) -> PlaceRef:
    name = end.name
    if name is None and stop is not None and isinstance(end.point, _wire.StopArea):
        name = stop.name
    return PlaceRef(_public_id(end.point), name)


def _call_timing(call: _schema.Timing | None) -> Timing | None:
    if call is None:
        return None
    return _timing(call.time, call.deviation, call.timeOmitted, call.passed)


def _vehicle_stop(stop: _schema.TripStop) -> VehicleStop:
    return VehicleStop(
        stop.id,
        stop.name,
        stop.pos,
        stop.scheduledPos,
        _call_timing(stop.arrival),
        _call_timing(stop.departure),
        any(t.canceled for t in (stop.arrival, stop.departure) if t),
    )


def vehicle_trip(leg_id: str) -> VehicleTrip:
    response = _wire.vehicle_trip(_text(leg_id, "Leg id"), _wire.new_deadline())
    return VehicleTrip(tuple(_vehicle_stop(stop) for stop in response.stops))
