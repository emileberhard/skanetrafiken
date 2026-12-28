import re
from decimal import Decimal
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, BeforeValidator, Field, StrictInt


def _meters(value: object) -> object:
    if not isinstance(value, str):
        return value
    match = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*(m|km)\s*", value, re.IGNORECASE)
    if match is None:
        raise ValueError("expected a distance such as '903 m' or '1,2 km'")
    meters = Decimal(match.group(1).replace(",", "."))
    if match.group(2).lower() == "km":
        meters *= 1000
    if meters != meters.to_integral_value():
        raise ValueError("expected a whole number of meters")
    return int(meters)


class Point(BaseModel):
    id2: str
    name: str
    type: str
    area: str | None = None
    lat: float
    lon: float


class Points(BaseModel):
    points: list[Point]


class StopTime(BaseModel):
    name: str
    id2: str | None = None
    time: AwareDatetime
    deviation: StrictInt | None = None
    timeOmitted: bool = False
    pos: str | None = None
    scheduledPos: str | None = None


class Notice(BaseModel):
    text: str


class Line(BaseModel):
    name: str
    type: str
    no: str | None = None
    towards: str | None = None
    distance: Annotated[int, BeforeValidator(_meters)] | None = None


class Link(BaseModel):
    id: str | None = None
    origin: StopTime = Field(alias="from")
    destination: StopTime = Field(alias="to")
    line: Line
    canceled: bool = False
    deviations: list[Notice]


class Journey(BaseModel):
    noOfChanges: int
    routeLinks: list[Link] = Field(min_length=1)
    deviationTags: list[Notice] = []


class Journeys(BaseModel):
    journeys: list[Journey]
    nextCursor: str | None = None
    prevCursor: str | None = None


class Timing(BaseModel):
    time: AwareDatetime
    deviation: StrictInt | None = None
    passed: bool | None = None
    canceled: bool = False
    timeOmitted: bool = False


class TripStop(BaseModel):
    name: str
    id: str | None = None
    pos: str | None = None
    scheduledPos: str | None = None
    arrival: Timing | None = None
    departure: Timing | None = None


class TripStops(BaseModel):
    stops: list[TripStop]


class ErrorDetail(BaseModel):
    Code: str
    Source: str
    Message: str
    Details: str | None = None


class ErrorEnvelope(BaseModel):
    Error: ErrorDetail
