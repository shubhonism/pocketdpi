"""pytest fixtures. Installing pocketdpi makes them available in every test."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from .client import Pocket


@pytest.fixture(scope="session")
def pocketdpi_server() -> Iterator[Pocket]:
    """One server for the whole test run."""
    from .server import running

    with running() as pocket:
        yield pocket


@pytest.fixture
def pocketdpi(pocketdpi_server: Pocket) -> Pocket:
    """A running pocketdpi with a clean country, reset before each test."""
    pocketdpi_server.reset()
    return pocketdpi_server
