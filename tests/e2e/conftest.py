"""Shared e2e fixtures: seed demo Nacos config via the console API contract."""

from collections.abc import Iterator

import pytest
from tests.support.nacos_api import NacosConsoleApi


@pytest.fixture(scope="session")
def nacos_api() -> Iterator[NacosConsoleApi]:
    api = NacosConsoleApi.from_env()
    try:
        yield api
    finally:
        api.close()


@pytest.fixture(scope="session", autouse=True)
def _seed_demo_nacos_agents(nacos_api: NacosConsoleApi) -> None:
    nacos_api.ensure_demo_agents()
