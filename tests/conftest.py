"""Fixtures for testing the Marstek integration."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

# Ensure the project root is importable so ``custom_components.marstek``
# resolves when the Home Assistant loader scans sys.path for it.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Enable loading custom integrations defined in the test directory."""
    yield


@pytest.fixture(autouse=True)
def no_real_udp_port_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the free-port probe out of the socket-blocked test harness.

    ``async_create_udp_client`` probes for a concrete port so the bound port can
    be logged and compared across rebinds; the harness forbids opening sockets
    directly. Tests that assert on the probe patch this themselves.
    """
    monkeypatch.setattr(
        "custom_components.marstek.helpers._allocate_local_port", lambda: 0
    )


@pytest.fixture(autouse=True)
def no_real_icmp(monkeypatch: pytest.MonkeyPatch) -> None:
    """The outage health check pings the device; tests must not hit the LAN.

    Defaults to "reachable" so a test that only exercises silence keeps the
    deterministic "device is up but not answering" path. Tests that assert a
    different ICMP outcome patch this themselves.
    """
    monkeypatch.setattr(
        "custom_components.marstek.connection_recovery.async_ping_host",
        AsyncMock(return_value=True),
    )
