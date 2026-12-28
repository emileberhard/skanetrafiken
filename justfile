default:
    @just --list

check:
    uv sync --locked
    uv run ruff check .
    uv run ruff format --check .
    uv run ty check
    uv run pytest

build:
    uv build --no-sources --clear
    test "$(uv run --isolated --no-project --with dist/*.whl skane --version)" = "skane $(uv version --short)"
