# skane

A public Python library and CLI for Skånetrafiken journey planning. Never commit credentials, personal data, private infrastructure or private paths. Read the [architecture record](docs/architecture.md) before changing a boundary or relying on an upstream field. `CLAUDE.md` is a symlink to this file.

| Path | Owns |
| --- | --- |
| `src/skane/_wire.py` | requests, paging, errors, time budget and retries |
| `src/skane/_schema.py` | upstream response models, loaded during the first request |
| `src/skane/_client.py` | place resolution, journey filtering and translation into public models |
| `src/skane/_models.py` | immutable public models, their JSON form and the Stockholm time zone |
| `src/skane/cli.py` | arguments, terminal output, and the one table of error kinds, meanings and exit codes, which also writes the help text |
| `tests/fixtures` | sanitized public responses; tests never access the network |
| `skills/skanetrafiken` | the skill agents use skane through |

## Invariants

- The library owns behavior; the CLI and the skill are entry points.
- The Python API and `--json` output are consumer contracts. Public fields become camelCase in JSON, except `origin` and `destination`, which are `from` and `to`.
- A missing delay is unknown and stays null; zero means on time. A trip's `departure` and `arrival` fall back to scheduled times.
- Never pick a place by a fuzzy match.
- Addresses and POIs have the public id `lat,lon`, which every command accepts back. A top-level `from` or `to` name is null when the input was coordinates, or a stop id that no returned trip names.
- `--line` keeps a trip only when every transit leg matches.
- Compare times in UTC. Python ignores the offset between two times in the same zone, which mixes up the hour that repeats in autumn.
- With `--json`, every `SkaneError` prints as JSON on stdout, argument errors included. The CLI looks for `--json` in argv because a parse error has no namespace yet.
- Lookups run concurrently; pages are sequential because each needs the previous cursor.
- TPS4007 on a later page ends the search. On the first page it remains a usage error.
- A filter test holds matching and excluded journeys together.

## Commands

| Command | Does |
| --- | --- |
| `just check` | locked sync, Ruff, ty and pytest; CI runs it on Python 3.12–3.15 |
| `just build` | builds both distributions and runs the wheel in an isolated environment; CI and the release run it |

## Release

Push an annotated `MAJOR.MINOR.PATCH` tag on main, newer than every other version tag. Its message becomes the release notes. The workflow waits for main's CI on that commit, builds with the tag as version, and then publishes the GitHub release and the PyPI package independently. Recover with a higher patch tag; never overwrite a release.

PyPI needs an account with a trusted publisher for `skane` and the `pypi` environment. Enable the repository variable `PYPI_ENABLED=true` only after that setup. Until then, install from GitHub.
