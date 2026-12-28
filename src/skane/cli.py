import argparse
import io
import itertools
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime
from typing import Never

from skane import (
    ArriveBy,
    DepartAt,
    InvalidResponseError,
    Leg,
    Place,
    SkaneError,
    StopTime,
    Timing,
    Trip,
    UnavailableError,
    UnresolvedPlaceError,
    UsageError,
    VehicleStop,
    stops,
    trips,
    vehicle_trip,
)
from skane._models import STOCKHOLM, JSONValue
from skane._wire import DEADLINE_SECONDS, VERSION


@dataclass(frozen=True, slots=True)
class _Failure:
    kind: str
    exit_code: int
    meaning: str


_FAILURES: dict[type[SkaneError], _Failure] = {
    UnresolvedPlaceError: _Failure("unresolved_place", 2, "a place matches no single name"),
    UsageError: _Failure("usage", 2, "invalid arguments"),
    UnavailableError: _Failure(
        "unavailable",
        3,
        f"Skånetrafiken unavailable or the {DEADLINE_SECONDS}-second deadline passed",
    ),
    InvalidResponseError: _Failure(
        "invalid_response", 4, "Skånetrafiken's response changed and skane needs repair"
    ),
}
EXIT_CODES = (
    "Exit codes: 0 success; 1 internal error; "
    + "; ".join(f"{f.exit_code} {f.kind}: {f.meaning}" for f in _FAILURES.values())
    + '. With --json, failures print {"error": {"kind", "message"}} to stdout.'
)


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise UsageError(f"{message}; see skane --help.")


def parser() -> Parser:
    p = Parser(
        prog="skane",
        description="Plan Skåne public transport journeys.",
        epilog="Example: skane trips 'Lund Jupitergatan' 'Malmö Kungsgatan' --line 171 --json. "
        + EXIT_CODES,
    )
    p.add_argument("--version", action="version", version=f"skane {VERSION}")
    sub = p.add_subparsers(dest="command", required=True, parser_class=Parser)
    places = sub.add_parser(
        "stops", help="Find places", epilog="Example: skane stops Jupitergatan --json"
    )
    places.add_argument("query", metavar="QUERY")
    journey = sub.add_parser(
        "trips",
        help="Plan journeys",
        epilog="Example: skane trips 'Lund C' 'Malmö C' --at '2026-11-03 08:00' --count 3",
    )
    journey.add_argument("origin", metavar="FROM")
    journey.add_argument("destination", metavar="TO")
    times = journey.add_mutually_exclusive_group()
    times.add_argument(
        "--at", metavar="TIME", help="Departure in Stockholm time; HH:MM means today, even if past"
    )
    times.add_argument(
        "--arrive-by",
        metavar="TIME",
        help="Arrival in Stockholm time; HH:MM means today, even if past",
    )
    journey.add_argument(
        "--line", help="Keep trips whose transit legs all match this line; trains use run numbers"
    )
    journey.add_argument("--count", type=int, default=5, help="Maximum trips (default 5)")
    leg = sub.add_parser(
        "leg",
        help="Stops of one vehicle trip",
        epilog="Example: skane leg 'ST¤SE¤276¤ServiceJourney¤…|2026-11-02' --json",
    )
    leg.add_argument("leg_id", metavar="LEG_ID")
    for child in (places, journey, leg):
        child.epilog = f"{child.epilog}. {EXIT_CODES}"
        child.add_argument("--json", action="store_true", help="Output JSON, including errors")
    return p


def local_time(value: str, today: date) -> datetime:
    try:
        if re.fullmatch(r"\d{2}:\d{2}", value):
            parsed = datetime.fromisoformat(f"{today} {value}")
        elif not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?", value
        ):
            raise ValueError("unsupported format")
        else:
            parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            return parsed
        a = parsed.replace(tzinfo=STOCKHOLM, fold=0)
        b = parsed.replace(tzinfo=STOCKHOLM, fold=1)
        if a.utcoffset() != b.utcoffset():
            raise ValueError("ambiguous or nonexistent local time; supply an ISO 8601 offset")
        return a
    except ValueError as exc:
        raise UsageError(
            f"Invalid time {value!r}: {exc}. Use HH:MM, YYYY-MM-DD HH:MM or ISO 8601 with offset."
        ) from exc


def _clock(value: StopTime | Timing | None) -> str:
    if value is None:
        return "—"
    scheduled = value.scheduled.strftime("%H:%M")
    if value.time_omitted:
        return f"--:-- (scheduled {scheduled})"
    if value.delay_minutes is None:
        return f"{scheduled} (scheduled)"
    if value.delay_minutes == 0:
        return f"{scheduled} (on time)"
    expected = value.expected.strftime("%H:%M") if value.expected else "--:--"
    return f"{scheduled}→{expected} ({value.delay_minutes:+d} min)"


def _cancelled(cancelled: bool) -> str:
    if not cancelled:
        return ""
    colored = sys.stdout.isatty() and "NO_COLOR" not in os.environ
    return " \033[1;31mCANCELLED\033[0m" if colored else " CANCELLED"


def _place_line(place: Place) -> str:
    return f"{place.id}  {place.name}  {place.type}  {place.area or '—'}  {place.lat},{place.lon}"


def _words(*values: str | None) -> str:
    return " ".join(value for value in values if value)


def _leg_text(leg: Leg) -> str:
    start, end = (
        _words(stop.name, stop.platform, _clock(stop)) for stop in (leg.origin, leg.destination)
    )
    label = _words(leg.name, leg.line, leg.towards)
    return f"{label} ({start} → {end}){_cancelled(leg.cancelled)}"


def _trip_line(trip: Trip) -> str:
    legs = " · ".join(_leg_text(leg) for leg in trip.legs)
    notices = "; ".join([*trip.notices, *(notice for leg in trip.legs for notice in leg.notices)])
    warning = f"  ⚠ {notices}" if notices else ""
    return f"{trip.departure:%Y-%m-%d %H:%M}–{trip.arrival:%H:%M}  {legs}{warning}"


def _stop_line(stop: VehicleStop) -> str:
    times = f"{_clock(stop.arrival)} / {_clock(stop.departure)}"
    return f"{times}  {stop.name}  {stop.platform or ''}{_cancelled(stop.cancelled)}"


def _report_error(error: SkaneError, as_json: bool) -> Never:
    failure = next(f for kind, f in _FAILURES.items() if isinstance(error, kind))
    if as_json:
        report: dict[str, JSONValue] = {"kind": failure.kind, "message": str(error)}
        if isinstance(error, UnresolvedPlaceError):
            report["candidates"] = [place.to_dict() for place in error.candidates]
        print(json.dumps({"error": report}, ensure_ascii=False))
    elif isinstance(error, UnresolvedPlaceError):
        choices = "; ".join(f"{p.name} ({p.id}, {p.type})" for p in error.candidates)
        print(f"skane: {error} Candidates: {choices or 'none'}.", file=sys.stderr)
    else:
        print(f"skane: {error}", file=sys.stderr)
    sys.exit(failure.exit_code)


def _run(args: argparse.Namespace) -> None:
    if args.command == "stops":
        places = stops(args.query)
        if args.json:
            print(json.dumps({"places": [p.to_dict() for p in places]}, ensure_ascii=False))
        else:
            for item in places:
                print(_place_line(item))
    elif args.command == "trips":
        today = datetime.now(STOCKHOLM).date()
        when = (
            DepartAt(local_time(args.at, today))
            if args.at is not None
            else ArriveBy(local_time(args.arrive_by, today))
            if args.arrive_by is not None
            else None
        )
        journeys = trips(args.origin, args.destination, when, line=args.line, count=args.count)
        if args.json:
            print(journeys.to_json())
        else:
            for item in journeys.trips:
                print(_trip_line(item))
    else:
        vehicle = vehicle_trip(args.leg_id)
        if args.json:
            print(vehicle.to_json())
        else:
            for item in vehicle.stops:
                print(_stop_line(item))


def wants_json(arguments: list[str]) -> bool:
    options = itertools.takewhile(lambda argument: argument != "--", arguments)
    return any(len(option) > 2 and "--json".startswith(option) for option in options)


def main() -> None:
    as_json = wants_json(sys.argv[1:])
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8" if as_json else None, errors="replace")
    try:
        _run(parser().parse_args())
    except SkaneError as exc:
        _report_error(exc, as_json)


if __name__ == "__main__":
    main()
