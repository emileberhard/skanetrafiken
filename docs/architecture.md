# Architecture

## Goals

A public, typed Python library and CLI that people and agents can use to plan journeys with Skånetrafiken without an account, a key or a server. A failure must be told apart from an empty answer, and an unknown delay from a punctual vehicle.

Ticketing, a departure board, caching and other operators are out of scope.

## Upstream API

The planner behind [skanetrafiken.se](https://www.skanetrafiken.se/) needs no key, but it is undocumented and can change. `src/skane/_wire.py` holds its address, headers, endpoints and paging. `src/skane/_schema.py` validates the response models. What the code can't show:

- No departure board is known that works without a key.
- **Realtime in journeys varies.** On 2026-11-02 at 07:15, journeys between Lund and Malmö carried a departure delay for 0 of 10 legs while RouteLink carried one for 7. On 2026-12-28 at 16:00, journeys carried one for all 45 legs checked, and it matched RouteLink for all 14 compared.
- **`passed`** on a RouteLink arrival or departure is true once the vehicle was observed there, false while it reports realtime but has not got there, and absent without realtime. 2,904 timings on 2026-11-17 and 568 on 2026-12-28 showed no other combination.
- **An expected time can lie in the past.** The delay at a stop ahead is the one the vehicle had at the last stop it passed. On 2026-11-17 a 171 scheduled 09:44 from Malmö Kungsgatan was expected 09:46 and left at 09:47, unpassed for the ninety seconds between.
- **Cancellation** appears only as `canceled: true`: on a journey leg when the requested section is cancelled, and on a RouteLink stop's arrival or departure. Train 1753 on 2026-11-02 was cancelled between Ystad and Simrishamn while Malmö–Ystad ran. Absence therefore means not cancelled.

## Decisions

- **The keyless planner over the official keyed API.** Users need no registration. The price is that a change upstream can break every installed version until a release fixes it.
- **Upstream models apart from public models.** `_client.py` translates between them, so an upstream rename does not change what callers see. Sharing one set of models would save code and make Skånetrafiken's field names and optionality part of our contract.
- **Required fields for what the API always sends.** Recorded fixtures cannot see upstream drift, so a rename must fail as `invalid_response` instead of reading as missing data. An optional field defaults only to what its observed absence means.
- **Journeys are not enriched with leg lookups.** That would cost one request per leg. `leg` exposes `passed`, so a caller who depends on a departure looks up that one leg and never infers it from the clock.
- **No fuzzy place selection.** A wrong stop gives a plausible wrong journey. A name must match exactly one place, ignoring case; otherwise the caller gets the candidates.
- **One 30-second budget per operation,** shared by lookups, pages and retries. urllib's timeout covers single socket operations but not DNS or a slowly dripping body, so each attempt runs in a daemon thread that the caller abandons at the attempt's limit. An abandoned GET may finish unseen.

## Expensive to change

The Python API and the `--json` output are consumer contracts. Changing a field's name, meaning or nullability breaks scripts and agents that nobody here can see.
