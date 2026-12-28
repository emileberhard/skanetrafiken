from __future__ import annotations

import gzip
import random
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import Message
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from importlib.metadata import version
from types import ModuleType
from typing import TYPE_CHECKING
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

if TYPE_CHECKING:
    from pydantic import BaseModel

    from skane._schema import ErrorDetail, Journey, Point, TripStops

from skane._errors import (
    InvalidResponseError,
    NoJourneysError,
    SkaneError,
    UnavailableError,
    UsageError,
)

BASE = "https://www.skanetrafiken.se/gw-tps/api"
VERSION = version("skane")
DEADLINE_SECONDS = 30
ATTEMPTS = 3
REQUEST_SECONDS = 12
LONGEST_RETRY_AFTER_SECONDS = 10
JOURNEY_PAGES = 10
HEADERS = {
    "Search-Engine-Environment": "TjP",
    "Accept-Language": "sv-SE",
    "Accept-Encoding": "gzip",
    "User-Agent": f"skane/{VERSION}",
}


@dataclass(frozen=True, slots=True)
class StopArea:
    id: str


@dataclass(frozen=True, slots=True)
class Location:
    lat: float
    lon: float


@dataclass(frozen=True, slots=True)
class JourneySearch:
    origin: StopArea | Location
    destination: StopArea | Location
    time: datetime | None
    arrive_by: bool


@dataclass(frozen=True, slots=True)
class _Reply:
    status: int
    body: bytes
    content_type: str
    retry_after: str | None


@dataclass(frozen=True, slots=True)
class _Retry:
    after: float
    reason: str


type _Rule = Callable[[int, ErrorDetail | None, str], SkaneError | None]


def _load_schema() -> ModuleType:
    from skane import _schema

    return _schema


def _error_detail(data: bytes) -> ErrorDetail | None:
    from pydantic import ValidationError

    try:
        return _load_schema().ErrorEnvelope.model_validate_json(data).Error
    except ValidationError:
        return None


def _message(path: str, status: int, detail: ErrorDetail | None) -> str:
    if detail is None:
        return f"Skånetrafiken {path} returned HTTP {status}."
    return (
        f"Skånetrafiken {path} returned HTTP {status} ({detail.Code}): "
        f"Message: {detail.Message}; Details: {detail.Details or 'none'}."
    )


def new_deadline() -> float:
    return time.monotonic() + DEADLINE_SECONDS


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise UnavailableError(
            f"Skånetrafiken request exceeded the {DEADLINE_SECONDS}-second deadline; "
            "try again later."
        )
    return remaining


def in_background[T](work: Callable[[], T]) -> Future[T]:
    future: Future[T] = Future()

    def run() -> None:
        try:
            future.set_result(work())
        except BaseException as exc:  # noqa: BLE001
            future.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    return future


def _open(request: Request, timeout: float) -> _Reply:
    try:
        with urlopen(request, timeout=timeout) as response:
            return _reply(response.status, response.headers, response.read())
    except HTTPError as exc:
        with exc:
            return _reply(exc.code, exc.headers, exc.read())


def _reply(status: int, headers: Message, body: bytes) -> _Reply:
    if headers.get("Content-Encoding") == "gzip":
        body = gzip.decompress(body)
    return _Reply(status, body, headers.get_content_type(), headers.get("Retry-After"))


def _retry_after(header: str | None, now: datetime) -> float:
    if not header:
        return 0.0
    try:
        return max(0.0, float(header))
    except ValueError:
        pass
    try:
        return max(0.0, (parsedate_to_datetime(header) - now).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _outcome[T: BaseModel](
    path: str, reply: _Reply, model: type[T], rule: _Rule, now: datetime
) -> T | _Retry:
    from pydantic import ValidationError

    if 200 <= reply.status < 300:
        if reply.content_type != "application/json":
            raise UnavailableError(
                f"Skånetrafiken {path} answered with {reply.content_type} instead of JSON; "
                "try again later."
            )
        try:
            return model.model_validate_json(reply.body)
        except ValidationError as exc:
            detail = _error_detail(reply.body)
            if detail is None:
                raise InvalidResponseError(
                    f"Skånetrafiken response for {path} is invalid; the API may have changed "
                    f"and skane needs repair: {str(exc)[:600]}"
                ) from exc
            error = UsageError if detail.Source == "Client" else UnavailableError
            raise error(_message(path, reply.status, detail)) from None
    detail = _error_detail(reply.body)
    message = _message(path, reply.status, detail)
    if (rejected := rule(reply.status, detail, message)) is not None:
        raise rejected
    if detail is not None and detail.Source == "Client":
        raise UsageError(message)
    if reply.status < 500 and reply.status != 429:
        raise UnavailableError(f"{message} Try again later.")
    wait = _retry_after(reply.retry_after, now)
    if wait > LONGEST_RETRY_AFTER_SECONDS:
        raise UnavailableError(f"{message} Retry after {reply.retry_after}.")
    return _Retry(wait, message)


def _get[T: BaseModel](
    path: str,
    params: dict[str, str],
    load_model: Callable[[], type[T]],
    deadline: float,
    rule: _Rule,
) -> T:
    url = BASE + path + ("?" + urlencode(params) if params else "")
    request = Request(url, headers=HEADERS)
    reason = ""
    for attempt in range(ATTEMPTS):
        wait = 0.0
        timeout = min(REQUEST_SECONDS, _remaining(deadline))
        pending = in_background(lambda timeout=timeout: _open(request, timeout))
        model = load_model()
        try:
            reply = pending.result(min(timeout, _remaining(deadline)))
        except TimeoutError:
            reason = f"no complete response within {timeout:.1f} seconds"
        except (OSError, HTTPException) as exc:
            reason = str(exc)
        else:
            _remaining(deadline)
            outcome = _outcome(path, reply, model, rule, datetime.now(UTC))
            if not isinstance(outcome, _Retry):
                return outcome
            wait, reason = outcome.after, outcome.reason
        if attempt < ATTEMPTS - 1:
            backoff = random.uniform(0.2, 0.5) * 2**attempt
            time.sleep(min(max(wait, backoff), _remaining(deadline)))
    _remaining(deadline)
    raise UnavailableError(
        f"Skånetrafiken {path} is unreachable or failing after retries: {reason}; try again later."
    )


def _moved_endpoint(status: int, detail: ErrorDetail | None, message: str) -> SkaneError | None:
    if status in (404, 410):
        return InvalidResponseError(
            f"{message} The API endpoint may have changed; skane needs repair."
        )
    return None


def _no_journeys(status: int, detail: ErrorDetail | None, message: str) -> SkaneError | None:
    if detail is not None and detail.Code == "TPS4007":
        return NoJourneysError(message)
    return _moved_endpoint(status, detail, message)


def _malformed_leg_id(status: int, detail: ErrorDetail | None, message: str) -> SkaneError | None:
    if (
        detail is not None
        and detail.Code == "TPS5001"
        and "Invalid pattern of serviceJourneyId" in (detail.Details or "")
    ):
        return UsageError(message)
    return None


def points(query: str, deadline: float) -> list[Point]:
    return _get(
        "/v2/Points", {"name": query}, lambda: _load_schema().Points, deadline, _moved_endpoint
    ).points


def _journey_point(prefix: str, point: StopArea | Location) -> dict[str, str]:
    match point:
        case StopArea(id):
            return {f"{prefix}PointId": id, f"{prefix}PointType": "STOP_AREA"}
        case Location(lat, lon):
            return {f"{prefix}PointId": f"{lat}#{lon}", f"{prefix}PointType": "LOCATION"}


def _journey_time(time: datetime) -> str:
    return time.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def journey_pages(search: JourneySearch, deadline: float) -> Iterator[list[Journey]]:
    params = {
        **_journey_point("from", search.origin),
        **_journey_point("to", search.destination),
        "arrival": str(search.arrive_by).lower(),
        "priority": "SHORTEST_TIME",
        "journeysAfter": "10",
        "walkSpeed": "NORMAL",
        "maxWalkDistance": "2000",
        "allowWalkToOtherStop": "true",
    }
    if search.time is not None:
        params["journeyDateTime"] = _journey_time(search.time)
    cursors: set[str] = set()
    for _ in range(JOURNEY_PAGES):
        try:
            page = _get(
                "/v2/Journey", params, lambda: _load_schema().Journeys, deadline, _no_journeys
            )
        except NoJourneysError:
            if not cursors:
                raise
            return
        yield page.journeys
        cursor = page.prevCursor if search.arrive_by else page.nextCursor
        if not cursor or cursor in cursors:
            return
        cursors.add(cursor)
        params["journeysAfter"] = "50"
        params["prevCursor" if search.arrive_by else "nextCursor"] = cursor


def vehicle_trip(leg_id: str, deadline: float) -> TripStops:
    return _get(
        "/v3/RouteLink/" + quote(leg_id, safe=""),
        {},
        lambda: _load_schema().TripStops,
        deadline,
        _malformed_leg_id,
    )
