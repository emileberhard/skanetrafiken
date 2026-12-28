import gzip
import io
import itertools
import json
import random
import subprocess
import sys
import threading
import unicodedata
from datetime import UTC, date, datetime
from email.message import Message
from http.client import IncompleteRead
from pathlib import Path
from queue import SimpleQueue
from typing import get_args
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.response import addinfourl
from zoneinfo import ZoneInfo

import pytest
from pydantic import BaseModel

import skane
from skane import _schema, _wire, cli

FIXTURES = Path(__file__).parent / "fixtures"
BUS_TRIPS = ("trips", "9021012081116000", "9021012080117000")


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
def run_cli(monkeypatch, capsys):
    def run(*args):
        monkeypatch.setattr(sys, "argv", ["skane", *args])
        cli.main()
        return capsys.readouterr().out

    return run


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def reject(*args, **kwargs):
        raise AssertionError("Tests must not access the network")

    monkeypatch.setattr(_wire, "urlopen", reject)


def ok(value, url, content_type="application/json; charset=utf-8"):
    headers = Message()
    headers["Content-Type"] = content_type
    body = value if isinstance(value, bytes) else json.dumps(value).encode()
    return addinfourl(io.BytesIO(body), headers, url, 200)


def http_error(url, status, body=b"", *, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError(url, status, "error", headers, io.BytesIO(body))


def respond(monkeypatch, response):
    def open_fixture(request, timeout):
        value = response(request.full_url) if callable(response) else response
        return ok(value, request.full_url)

    monkeypatch.setattr(_wire, "urlopen", open_fixture)


@pytest.fixture
def cli_error(run_cli, capsys):
    def check(*args, code, kind):
        with pytest.raises(SystemExit) as exited:
            run_cli(*args, "--json")
        assert exited.value.code == code
        error = json.loads(capsys.readouterr().out)["error"]
        assert error["kind"] == kind
        assert error["message"]
        return error

    return check


def bus_search(url):
    if urlparse(url).path.endswith("/Points"):
        return fixture("points.json")
    return fixture("journey-bus.json")


UNUSED_FIELDS = {
    "ErrorDetail": {"Parameters"},
    "ErrorEnvelope": {"Api"},
    "Journey": {"deviationTag", "id", "journeyKey", "sequenceNo", "transportMode"},
    "Journeys": {
        "api",
        "id",
        "refreshRateSeconds",
        "time",
        "tooLongWalkJourneys",
        "usedSearchTime",
    },
    "Line": {
        "color",
        "gid",
        "iconColor",
        "lineNo",
        "lineNoString",
        "occupancySupport",
        "operatorId",
        "operatorName",
        "outlineColor",
        "runNo",
        "subType",
    },
    "Link": {"operatingDayDate"},
    "Notice": {"infoLinks", "prio"},
    "Point": {"countryCode", "countyCode"},
    "Points": {"api"},
    "StopTime": {
        "coordinate",
        "passed",
        "scheduledStopPointCoordinate",
        "stopPointCoordinate",
        "timePoint",
    },
    "Timing": {"observedTime", "timePoint"},
    "TripStops": {"api", "refreshRateSeconds", "stopHash", "time"},
}


def nested_models(annotation):
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    return [model for inner in get_args(annotation) for model in nested_models(inner)]


def unread_fields(model, value):
    if isinstance(value, list):
        return {field for item in value for field in unread_fields(model, item)}
    known = {f.alias or name: f.annotation for name, f in model.model_fields.items()}
    unread = {(model.__name__, name) for name in value.keys() - known.keys()}
    for name in value.keys() & known.keys():
        for inner in nested_models(known[name]):
            if value[name] is not None:
                unread |= unread_fields(inner, value[name])
    return unread


def test_every_recorded_field_is_read_or_deliberately_unused():
    replies = {
        "error": _schema.ErrorEnvelope,
        "journey": _schema.Journeys,
        "points": _schema.Points,
        "route": _schema.TripStops,
    }
    found = set()
    for path in FIXTURES.glob("*.json"):
        found |= unread_fields(replies[path.stem.split("-")[0]], fixture(path.name))
    assert found == {(model, name) for model, names in UNUSED_FIELDS.items() for name in names}


def test_bus_json_contract(monkeypatch, run_cli):
    respond(monkeypatch, bus_search)
    args = ("trips", "lund jupitergatan", "9021012080117000")
    result = json.loads(run_cli(*args, "--at", "2026-11-02T05:09Z", "--count", "1", "--json"))
    (trip,) = result["trips"]
    (leg,) = trip["legs"]
    assert set(result) == {"from", "to", "trips"}
    assert set(trip) == {"departure", "arrival", "changes", "notices", "legs"}
    assert set(leg) == {
        "id",
        "mode",
        "name",
        "line",
        "towards",
        "cancelled",
        "notices",
        "from",
        "to",
        "distanceMeters",
    }
    assert result["from"] == {"id": "9021012081116000", "name": "Lund Jupitergatan"}
    assert trip["departure"] == "2026-11-02T06:09:00+01:00"
    assert trip["arrival"] == "2026-11-02T06:26:00+01:00"
    assert (leg["mode"], leg["line"], leg["towards"]) == ("bus", "171", "Malmö Södervärn")
    assert leg["from"] == {
        "id": "9021012081116000",
        "name": "Lund Jupitergatan",
        "platform": "Läge A",
        "scheduledPlatform": "Läge A",
        "scheduled": "2026-11-02T06:09:00+01:00",
        "expected": None,
        "delayMinutes": None,
        "timeOmitted": False,
    }


def test_leg_realtime_and_omitted_time(monkeypatch, run_cli):
    raw = fixture("route-realtime.json")
    raw["stops"][0]["departure"]["timeOmitted"] = True
    respond(monkeypatch, raw)
    first, second = json.loads(run_cli("leg", "leg-id", "--json"))["stops"][:2]
    assert first["departure"] == {
        "scheduled": "2026-11-02T02:21:00+01:00",
        "expected": None,
        "delayMinutes": None,
        "timeOmitted": True,
        "passed": True,
    }
    assert second["arrival"]["expected"] == "2026-11-02T02:26:00+01:00"
    assert second["arrival"]["delayMinutes"] == -1
    assert "--:-- (scheduled 02:21)" in run_cli("leg", "leg-id")


def test_leg_distinguishes_passed_upcoming_and_untracked_stops(monkeypatch, run_cli):
    raw = fixture("route-realtime.json")
    untracked = raw["stops"][4]["departure"]
    del untracked["deviation"], untracked["passed"]
    respond(monkeypatch, raw)
    stops = json.loads(run_cli("leg", "leg-id", "--json"))["stops"]
    assert [stop["departure"]["passed"] for stop in stops[:5]] == [True, True, True, False, None]
    rendered = run_cli("leg", "leg-id")
    assert "02:21 (on time)" in rendered
    assert "02:44 (scheduled)" in rendered


def test_journey_notices_and_cancellation(monkeypatch, run_cli):
    raw = fixture("journey-cancelled.json")
    raw_train, raw_bus = raw["journeys"]
    raw_train["deviationTags"].extend(raw_bus["deviationTags"])
    respond(monkeypatch, raw)
    args = ("trips", "9021012086239000", "9021012091069000")
    result = json.loads(run_cli(*args, "--at", "2026-11-02 05:00", "--count", "2", "--json"))
    bus, train = result["trips"]
    assert bus["legs"][0]["cancelled"] is False
    assert bus["notices"] == ["1 ANMÄRKNING"]
    assert bus["legs"][0]["notices"][0].startswith("Turen går skoldagar.")
    assert train["legs"][0]["cancelled"] is True
    assert train["notices"] == ["INSTÄLLD", "1 ANMÄRKNING"]
    assert train["legs"][0]["notices"][0].startswith("Tåget är inställt Ystad station")


def test_leg_marks_only_the_cancelled_section(monkeypatch, run_cli):
    respond(monkeypatch, fixture("route-cancelled.json"))
    stops = json.loads(run_cli("leg", "1753", "--json"))["stops"]
    cancelled = ["Köpingebro station", "Tomelilla station", "Gärsnäs station", "Simrishamn station"]
    assert [stop["name"] for stop in stops if stop["cancelled"]] == cancelled
    by_name = {stop["name"]: stop for stop in stops}
    assert by_name["Ystad station"]["cancelled"] is False
    assert by_name["Köpingebro station"]["arrival"]["delayMinutes"] is None
    lines = [line for line in run_cli("leg", "1753").splitlines() if "CANCELLED" in line]
    for station, line in zip(cancelled, lines, strict=True):
        assert station in line


def test_unresolved_place_has_structured_candidates_and_cli_exit_2(monkeypatch, cli_error):
    respond(monkeypatch, bus_search)
    with pytest.raises(skane.UnresolvedPlaceError) as caught:
        skane.trips("Lundavägen 1", "123")
    assert caught.value.query == "Lundavägen 1"
    assert {p.area for p in caught.value.candidates if p.name == "Lundavägen 1"} == {
        "Saxtorp",
        "Dalby",
    }

    error = cli_error("trips", "Jupitergatan", "123", code=2, kind="unresolved_place")
    assert any(
        c["id"] == "9021012081116000"
        and c["name"] == "Lund Jupitergatan"
        and c["type"] == "STOP_AREA"
        for c in error["candidates"]
    )


def test_returned_places_are_reusable(monkeypatch):
    raw = fixture("points.json")
    address = next(p for p in raw["points"] if p["name"] == "Jupitergatan 1")
    address["type"] = "NEW_PLACE_TYPE"
    respond(monkeypatch, raw)
    places = skane.stops("Jupitergatan")
    chosen = next(p for p in places if p.type == "NEW_PLACE_TYPE")
    assert chosen.id == "56.096801,12.754253"
    assert any(p.id == "9021012081116000" for p in places)
    response = fixture("journey-walk.json")
    requests = []

    def journey(url):
        query = parse_qs(urlparse(url).query)
        requests.append((query["fromPointType"], query["fromPointId"]))
        return response

    respond(monkeypatch, journey)
    when = skane.DepartAt(datetime(2026, 11, 2, tzinfo=UTC))
    result = skane.trips(chosen, "9021012081216000", when, count=1)
    assert result.origin == skane.PlaceRef(chosen.id, "Jupitergatan 1")
    again = skane.trips(result.origin.id, "9021012081216000", when, count=1)
    assert again.origin == skane.PlaceRef(chosen.id, None)
    assert requests == [(["LOCATION"], ["56.096801#12.754253"])] * 2


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("from", {"deviation": False}),
        ("line", {"distance": "about a kilometre"}),
        ("deviations", None),
    ],
)
def test_invalid_upstream_leg_exits_4(monkeypatch, cli_error, field, value):
    raw = fixture("journey-walk.json")
    link = raw["journeys"][0]["routeLinks"][0]
    if value is None:
        del link[field]
    else:
        link[field].update(value)
    respond(monkeypatch, raw)
    cli_error("trips", "55.603,13.003", "9021012081216000", code=4, kind="invalid_response")


def test_line_filter_pages_past_mixed_trips_and_deduplicates(monkeypatch, run_cli):
    bus = fixture("journey-bus.json")
    first = bus["journeys"][0]
    leg = first["routeLinks"][0]
    transfer = dict(leg, line=dict(leg["line"], no="5"))
    mixed = dict(first, routeLinks=[leg, transfer])
    first_page = dict(bus, journeys=[mixed, first], nextCursor="page-two")
    second_page = dict(bus, nextCursor=None)

    def page(url):
        cursor = parse_qs(urlparse(url).query).get("nextCursor")
        return second_page if cursor == ["page-two"] else first_page

    respond(monkeypatch, page)
    args = (*BUS_TRIPS, "--count", "2", "--at", "2026-11-02 06:09", "--json")
    result = json.loads(run_cli(*args, "--line", "171"))
    assert result["from"] == {"id": "9021012081116000", "name": "Lund Jupitergatan"}
    trips = result["trips"]
    assert [t["departure"] for t in trips] == [
        "2026-11-02T06:09:00+01:00",
        "2026-11-02T06:17:00+01:00",
    ]
    assert [leg["line"] for trip in trips for leg in trip["legs"]] == ["171", "171"]
    assert json.loads(run_cli(*args, "--line", "5"))["trips"] == []


def test_arrive_by_pages_backwards(monkeypatch, run_cli):
    bus = fixture("journey-bus.json")
    first = dict(bus, journeys=bus["journeys"][1:], prevCursor="earlier")
    earlier = dict(bus, journeys=bus["journeys"][:1], prevCursor=None)
    requests = []

    def page(url):
        query = parse_qs(urlparse(url).query)
        requests.append(query)
        return earlier if query.get("prevCursor") == ["earlier"] else first

    respond(monkeypatch, page)
    result = json.loads(
        run_cli(*BUS_TRIPS, "--arrive-by", "2026-11-02 06:35", "--count", "2", "--json")
    )
    assert [request["journeysAfter"] for request in requests] == [["10"], ["50"]]
    assert requests[0]["arrival"] == ["true"]
    assert requests[0]["journeyDateTime"] == ["2026-11-02T05:35:00.000Z"]
    assert [t["departure"] for t in result["trips"]] == [
        "2026-11-02T06:09:00+01:00",
        "2026-11-02T06:17:00+01:00",
    ]


def test_an_empty_later_page_keeps_the_trips_already_found(monkeypatch, run_cli, cli_error):
    empty = {"Error": {"Code": "TPS4007", "Source": "Client", "Message": "No journeys found."}}
    bus = fixture("journey-bus.json")

    def page(request, timeout):
        if parse_qs(urlparse(request.full_url).query).keys() & {"nextCursor", "prevCursor"}:
            raise http_error(request.full_url, 400, json.dumps(empty).encode())
        return ok(bus, request.full_url)

    monkeypatch.setattr(_wire, "urlopen", page)
    for option, at in (("--at", "2026-11-02 05:00"), ("--arrive-by", "2026-11-02 23:00")):
        result = json.loads(run_cli(*BUS_TRIPS, option, at, "--count", "60", "--json"))
        assert len(result["trips"]) == len(bus["journeys"])

    def nothing(request, timeout):
        raise http_error(request.full_url, 400, json.dumps(empty).encode())

    monkeypatch.setattr(_wire, "urlopen", nothing)
    error = cli_error(*BUS_TRIPS, code=2, kind="usage")
    assert "No journeys found." in error["message"]


def test_dst_and_bare_time_means_today():
    today = date(2026, 11, 2)
    assert cli.local_time("08:00", today).isoformat() == "2026-11-02T08:00:00+01:00"
    assert cli.local_time("2026-07-01 08:00", today).isoformat().endswith("+02:00")
    assert cli.local_time("2026-12-01 08:00", today).isoformat().endswith("+01:00")
    with pytest.raises(skane.UsageError, match="ambiguous"):
        cli.local_time("2026-10-25 02:30", today)
    with pytest.raises(skane.UsageError, match="nonexistent"):
        cli.local_time("2026-03-29 02:30", today)


def test_bare_and_dated_times_mean_the_same():
    def meaning(value):
        try:
            return cli.local_time(value, date(2026, 11, 2))
        except skane.UsageError:
            return None

    for hour, minute in itertools.product(range(30), (0, 30, 59, 60)):
        bare = f"{hour:02}:{minute:02}"
        assert meaning(bare) == meaning(f"2026-11-02 {bare}"), bare


def test_walk_distance_and_train_mode(monkeypatch, run_cli):
    raw = fixture("journey-walk.json")
    respond(monkeypatch, raw)
    args = (
        "trips",
        "55.603,13.003",
        "9021012081216000",
        "--at",
        "2026-11-02 03:00",
        "--count",
        "1",
    )

    result = json.loads(run_cli(*args, "--line", "1180", "--json"))
    assert result["from"] == {"id": "55.603,13.003", "name": None}
    assert result["to"] == {"id": "9021012081216000", "name": "Lund C"}
    walk, train = result["trips"][0]["legs"]
    assert (walk["mode"], walk["distanceMeters"], walk["line"]) == ("walk", 903, None)
    assert walk["id"] is None
    assert train["mode"] == "train"
    assert train["id"] == "ST¤SE¤276¤ServiceJourney¤1120000388330585|2026-11-01"
    assert (train["from"]["platform"], train["from"]["scheduledPlatform"]) == ("Spår 4a", "Spår 3a")
    walk_line = raw["journeys"][0]["routeLinks"][0]["line"]
    walk_line["distance"] = "1,2 km"
    assert json.loads(run_cli(*args, "--json"))["trips"][0]["legs"][0]["distanceMeters"] == 1200
    del walk_line["distance"]
    assert json.loads(run_cli(*args, "--json"))["trips"][0]["legs"][0]["distanceMeters"] is None


def test_arrive_by_uses_live_arrival_without_inventing_departure(monkeypatch, run_cli):
    respond(monkeypatch, fixture("journey-realtime.json"))
    args = ("trips", "9021012080000000", "9021012045007000")
    result = json.loads(run_cli(*args, "--arrive-by", "2026-11-02 03:10", "--count", "1", "--json"))
    (trip,) = result["trips"]
    leg = trip["legs"][0]
    assert leg["from"]["expected"] is None
    assert trip["departure"] == "2026-11-02T02:35:00+01:00"
    assert leg["to"]["scheduled"] == "2026-11-02T03:15:00+01:00"
    assert leg["to"]["expected"] == trip["arrival"] == "2026-11-02T03:10:00+01:00"
    assert leg["to"]["delayMinutes"] == -5


def test_error_envelopes_and_fixed_endpoint_404(monkeypatch, cli_error):
    calls = []

    def reject(request, timeout):
        url = request.full_url
        calls.append(url)
        if "/RouteLink/" in url:
            raise http_error(url, 502, (FIXTURES / "error-leg.json").read_bytes())
        if "/Journey?" in url:
            raise http_error(url, 400, (FIXTURES / "error-client.json").read_bytes())
        raise http_error(url, 404)

    monkeypatch.setattr(_wire, "urlopen", reject)
    error = cli_error("trips", "123", "456", code=2, kind="usage")
    assert "Departure point could not be found" in error["message"]
    error = cli_error("leg", "bad", code=2, kind="usage")
    assert "Invalid pattern of serviceJourneyId" in error["message"]
    cli_error("stops", "Lund", code=4, kind="invalid_response")
    assert len(calls) == 3


def test_incomplete_read_retries_then_json_exit_3(monkeypatch, cli_error):
    calls = []

    def unavailable(request, timeout):
        calls.append(request.full_url)
        raise IncompleteRead(b"partial")

    monkeypatch.setattr(_wire, "urlopen", unavailable)
    monkeypatch.setattr(_wire.time, "sleep", lambda seconds: None)
    cli_error("stops", "Lund", code=3, kind="unavailable")
    assert len(calls) == 3


def test_deadline_covers_pagination_and_retry(monkeypatch, cli_error):
    elapsed = 0.0
    timeouts = []
    bus = fixture("journey-bus.json")

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def open_page(request, timeout):
        timeouts.append(timeout)
        if len(timeouts) == 3:
            advance(9.875)
            raise TimeoutError("connection timed out")
        advance(10)
        return ok(dict(bus, nextCursor=str(len(timeouts))), request.full_url)

    monkeypatch.setattr(_wire.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(_wire.time, "sleep", advance)
    monkeypatch.setattr(_wire, "urlopen", open_page)
    cli_error(*BUS_TRIPS, "--at", "2026-11-02 00:00", code=3, kind="unavailable")
    assert len(timeouts) == 3
    assert timeouts[0] < 30
    assert timeouts[-1] == 10
    assert elapsed == 30


def test_repeated_autumn_hour_keeps_its_two_passes_apart(monkeypatch):
    raw = fixture("journey-bus.json")
    first, second = raw["journeys"]
    for journey, hour in ((first, "00"), (second, "01")):
        link = journey["routeLinks"][0]
        link["id"] = None
        link["from"]["time"] = f"2026-10-25T{hour}:40:00Z"
        link["to"]["time"] = f"2026-10-25T{hour}:55:00Z"
    respond(monkeypatch, raw)
    departures = []
    for fold in (0, 1):
        when = datetime(2026, 10, 25, 2, 30, tzinfo=ZoneInfo("Europe/Stockholm"), fold=fold)
        result = skane.trips(*BUS_TRIPS[1:], skane.DepartAt(when), count=2)
        departures.append([trip.departure.isoformat() for trip in result.trips])
    summer, winter = "2026-10-25T02:40:00+02:00", "2026-10-25T02:40:00+01:00"
    assert departures == [[summer, winter], [winter]]


def test_past_explicit_departure_and_aware_input(monkeypatch):
    respond(monkeypatch, fixture("journey-realtime.json"))
    when = skane.DepartAt(datetime(2026, 11, 2, 3, 0, tzinfo=ZoneInfo("Europe/Stockholm")))
    result = skane.trips("9021012080000000", "9021012045007000", when, count=1)
    assert result.trips[0].departure.isoformat() == "2026-11-02T03:35:00+01:00"
    for choice in (skane.DepartAt, skane.ArriveBy):
        with pytest.raises(skane.UsageError):
            choice(datetime(2026, 11, 2, 8, 0))


def test_leg_boolean_delay_is_invalid(monkeypatch, cli_error):
    raw = fixture("route-realtime.json")
    raw["stops"][0]["departure"]["deviation"] = True
    respond(monkeypatch, raw)
    cli_error("leg", "leg-id", code=4, kind="invalid_response")


def test_omitted_journey_stop_time_is_unknown(monkeypatch, run_cli):
    raw = fixture("journey-bus.json")
    first, second = raw["journeys"]
    first["routeLinks"][0]["from"].update(deviation=0, timeOmitted=True)
    second["routeLinks"][0]["from"]["deviation"] = 0
    respond(monkeypatch, raw)
    args = (*BUS_TRIPS, "--at", "2026-11-02 00:00", "--count", "2")
    omitted, on_time = json.loads(run_cli(*args, "--json"))["trips"]
    stop = omitted["legs"][0]["from"]
    assert stop["timeOmitted"] is True
    assert stop["expected"] is None
    assert stop["delayMinutes"] is None
    departure = on_time["legs"][0]["from"]
    assert departure["delayMinutes"] == 0
    assert departure["expected"] == "2026-11-02T06:17:00+01:00"
    rendered = run_cli(*args)
    assert "--:-- (scheduled 06:09)" in rendered
    assert "06:17 (on time)" in rendered
    assert "06:26 (scheduled)" in rendered


def test_retry_after_paces_the_next_attempt(monkeypatch, run_cli):
    calls, sleeps = [], []

    def throttled_once(request, timeout):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise http_error(request.full_url, 429, retry_after="2")
        return ok(fixture("points.json"), request.full_url)

    monkeypatch.setattr(_wire, "urlopen", throttled_once)
    monkeypatch.setattr(_wire.time, "sleep", sleeps.append)
    result = json.loads(run_cli("stops", "Jupitergatan", "--json"))
    assert len(calls) == 2
    assert sleeps == [2.0]
    assert any(place["id"] == "9021012081116000" for place in result["places"])


@pytest.mark.parametrize("retry_after", ["30", "Fri, 01 Jan 2100 00:00:00 GMT"])
def test_distant_retry_after_fails_without_waiting(monkeypatch, cli_error, retry_after):
    calls, sleeps = [], []

    def throttled(request, timeout):
        calls.append(request.full_url)
        raise http_error(request.full_url, 503, retry_after=retry_after)

    monkeypatch.setattr(_wire, "urlopen", throttled)
    monkeypatch.setattr(_wire.time, "sleep", sleeps.append)
    error = cli_error("stops", "Lund", code=3, kind="unavailable")
    assert len(calls) == 1
    assert not sleeps
    assert retry_after in error["message"]


def test_server_errors_retry_until_attempts_run_out(monkeypatch, cli_error):
    calls, sleeps = [], []

    def failing(request, timeout):
        calls.append(request.full_url)
        raise http_error(request.full_url, 502)

    monkeypatch.setattr(_wire, "urlopen", failing)
    monkeypatch.setattr(_wire.time, "sleep", sleeps.append)
    error = cli_error("stops", "Lund", code=3, kind="unavailable")
    assert len(calls) == 3
    assert len(sleeps) == 2
    assert "502" in error["message"]


def test_gzip_replies_read_like_plain_ones(monkeypatch, run_cli, cli_error):
    def compressed(reply):
        reply.headers["Content-Encoding"] = "gzip"
        reply.fp = io.BytesIO(gzip.compress(reply.read()))
        reply.read = reply.fp.read
        return reply

    monkeypatch.setattr(
        _wire,
        "urlopen",
        lambda request, timeout: compressed(ok(fixture("points.json"), request.full_url)),
    )
    assert json.loads(run_cli("stops", "Lund", "--json"))["places"]

    def rejected(request, timeout):
        body = json.dumps(fixture("error-client.json")).encode()
        raise compressed(http_error(request.full_url, 400, body))

    monkeypatch.setattr(_wire, "urlopen", rejected)
    error = cli_error("trips", "1", "2", code=2, kind="usage")
    assert "Departure point could not be found." in error["message"]


def test_non_json_success_is_unavailable_not_a_changed_api(monkeypatch, cli_error):
    monkeypatch.setattr(
        _wire, "urlopen", lambda request, timeout: ok(b"<html>", request.full_url, "text/html")
    )
    error = cli_error("stops", "Lund", code=3, kind="unavailable")
    assert "text/html" in error["message"]


def test_stalled_requests_are_abandoned_before_they_reply(monkeypatch, cli_error):
    pending = SimpleQueue()
    release = threading.Event()
    points = fixture("points.json")

    def stall(request, timeout):
        pending.put(threading.current_thread())
        release.wait(timeout=2)
        return ok(points, request.full_url)

    monkeypatch.setattr(_wire, "urlopen", stall)
    monkeypatch.setattr(_wire, "DEADLINE_SECONDS", 0.001)
    monkeypatch.setattr(_wire.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(_wire.time, "sleep", lambda seconds: None)
    try:
        cli_error("stops", "Lund", code=3, kind="unavailable")
        workers = [pending.get(timeout=2) for _ in range(3)]
    finally:
        release.set()
    for worker in workers:
        worker.join(timeout=2)
        assert not worker.is_alive()


def test_a_rejected_place_does_not_wait_for_the_other_lookup(monkeypatch, cli_error):
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def stall(request, timeout):
        started.set()
        release.wait(timeout=5)
        finished.set()
        return ok(fixture("points.json"), request.full_url)

    monkeypatch.setattr(_wire, "urlopen", stall)
    error = cli_error("trips", "99,13", "Malmö C", code=2, kind="usage")
    assert "Invalid coordinates" in error["message"]
    assert not finished.is_set()
    release.set()
    assert started.wait(timeout=5)
    assert finished.wait(timeout=5)


def test_an_unexpected_failure_in_a_request_surfaces_as_itself(monkeypatch):
    def broken(request, timeout):
        raise LookupError("defect")

    monkeypatch.setattr(_wire, "urlopen", broken)
    with pytest.raises(LookupError, match="defect"):
        skane.stops("Lund")


PIECES = ["", " ", "Lund C", "o\u0308", "\udcf6", "1", "55.6,13.0", "99,13", "0001-01-01 00:00"]
PIECES += ["9999-12-31T23:59-05:00", "9999-12-31 23:59", "24:00", "¤|/..", "--js", "--", "171"]


def test_no_input_crashes_and_every_json_failure_is_json(monkeypatch, capsys):
    def answer(url):
        return fixture("route-realtime.json") if "/RouteLink/" in url else bus_search(url)

    respond(monkeypatch, answer)
    pick = random.Random(1)
    commands = [
        lambda: ["stops", pick.choice(PIECES)],
        lambda: ["leg", pick.choice(PIECES)],
        lambda: ["trips", pick.choice(PIECES), pick.choice(PIECES)],
        lambda: ["trips", "1", "2", pick.choice(["--at", "--arrive-by"]), pick.choice(PIECES)],
        lambda: ["trips", "1", "2", "--line", pick.choice(PIECES)],
    ]
    for _ in range(300):
        args = [*pick.choice(commands)(), *pick.choice([[], ["--json"], ["--js"], ["--", "x"]])]
        monkeypatch.setattr(sys, "argv", ["skane", *args])
        code = 0
        try:
            cli.main()
        except SystemExit as exited:
            code = exited.code
        assert code in {0, 2}, args
        out = capsys.readouterr().out
        if cli.wants_json(args):
            json.loads(out)
        else:
            assert code == 0 or not out, args


def test_an_empty_value_is_never_an_absent_option(monkeypatch, cli_error):
    respond(monkeypatch, bus_search)
    for option in ("--at", "--arrive-by", "--line"):
        cli_error(*BUS_TRIPS, option, "", code=2, kind="usage")
    cli_error("leg", "", code=2, kind="usage")


def test_place_names_match_however_they_are_typed(monkeypatch):
    raw = fixture("points.json")
    names = [p["name"] for p in raw["points"] if "ö" in p["name"].casefold()]
    assert names
    requested = []

    def answer(url):
        if urlparse(url).path.endswith("/Points"):
            requested.append(parse_qs(urlparse(url).query)["name"][0])
            return raw
        return fixture("journey-bus.json")

    respond(monkeypatch, answer)
    for name in names:
        assert skane.trips(f" {unicodedata.normalize('NFD', name)} ", "1").origin.name == name
        assert requested.pop() == name


def test_output_survives_a_legacy_encoding(monkeypatch):
    respond(monkeypatch, bus_search)
    for arguments in ([], ["--json"]):
        raw = io.BytesIO()
        monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
        monkeypatch.setattr(
            sys, "argv", ["skane", *BUS_TRIPS, "--at", "2026-11-02 05:00", *arguments]
        )
        cli.main()
        sys.stdout.flush()
        if arguments:
            assert json.loads(raw.getvalue())["to"]["name"] == "Malmö Kungsgatan"
        else:
            assert "Malmö Kungsgatan" in raw.getvalue().decode("cp1252")


@pytest.mark.parametrize(("option", "invalid"), [("--count", "three"), ("--at", "tomorrow")])
def test_argument_errors_are_json_usage_errors(cli_error, option, invalid):
    error = cli_error("trips", "1", "2", option, invalid, code=2, kind="usage")
    assert invalid in error["message"]


def test_importing_the_cli_leaves_pydantic_to_the_first_request():
    code = "import sys, skane.cli; sys.exit('pydantic' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
