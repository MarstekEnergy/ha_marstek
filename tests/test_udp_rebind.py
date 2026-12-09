"""Behaviour tests for the automatic UDP socket rebind.

A Marstek device can keep answering ping while it silently drops requests from
one (source IP, source port) session. These tests drive the coordinator's
budget and the manager that actually replaces the socket.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiomarstek import MarstekNoResponse
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.marstek.connection_recovery import (
    ISSUE_CONNECTION_LOST,
    ISSUE_REBIND_EXHAUSTED,
    REBIND_AFTER_SILENT_POLLS,
    REBIND_BACKOFF_INTERVAL,
    REBIND_DAILY_LIMIT,
    REBIND_MAX_ATTEMPTS,
    REBIND_RETRY_DELAYS,
    entry_issue_id,
)
from custom_components.marstek.const import DOMAIN, SCAN_INTERVAL
from custom_components.marstek.coordinator import (
    MAX_SILENT_POLLS,
    MarstekDataUpdateCoordinator,
)
from custom_components.marstek.helpers import (
    MarstekUDPClientManager,
    async_ping_host,
)

DEVICE_IP = "192.168.1.50"
DEVICE_PORT = 30000


class _FakeSocket:
    """Enough of a UDP socket for the source-port bookkeeping."""

    def __init__(self, port: int) -> None:
        self._port = port
        self.closed = False

    def getsockname(self) -> tuple[str, int]:
        return ("0.0.0.0", self._port)  # noqa: S104

    def close(self) -> None:
        self.closed = True


def _client_with_socket(port: int) -> MagicMock:
    client = MagicMock()
    client._socket = _FakeSocket(port)
    client.async_cleanup = AsyncMock()
    return client


@pytest.fixture
def manager() -> MagicMock:
    """A client manager that reports success but never touches a socket."""
    fake = MagicMock()
    fake.async_rebind = AsyncMock(return_value=True)
    fake.source_port = 30005
    fake.source_port_history = (30005,)
    return fake


@pytest.fixture
def coordinator(
    hass: HomeAssistant, manager: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> MarstekDataUpdateCoordinator:
    """A coordinator whose device silently drops every poll."""
    # No real quiet-gap sleeps: the probe would otherwise wait 0.8 s per poll.
    monkeypatch.setattr("custom_components.marstek.session.DEVICE_QUIET_GAP", 0.0)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="rebind-device",
        data={CONF_HOST: DEVICE_IP, CONF_PORT: DEVICE_PORT},
    )
    entry.add_to_hass(hass)
    client = MagicMock()
    client.get_device_status = AsyncMock(side_effect=MarstekNoResponse("no answer"))
    client.is_polling_paused = MagicMock(return_value=False)
    client.get_device_info = AsyncMock(return_value=MagicMock())
    coordinator = MarstekDataUpdateCoordinator(hass, entry, client, manager)
    coordinator.device_info = MagicMock(device_type="Venus E")
    coordinator.data = SimpleNamespace(manual_slots=None)
    return coordinator


@pytest.fixture(autouse=True)
def reachable(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Default the ICMP gate to "the device is up"."""
    pinger = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "custom_components.marstek.connection_recovery.async_ping_host", pinger
    )
    return pinger


async def _silent_polls(coordinator: MarstekDataUpdateCoordinator, count: int) -> None:
    for _ in range(count):
        with contextlib.suppress(UpdateFailed):
            await coordinator._async_update_data()


def _issue(hass: HomeAssistant, entry_id: str, kind: str) -> ir.IssueEntry | None:
    """Return the Repairs issue this entry raised for one kind, if any."""
    return ir.async_get(hass).async_get_issue(DOMAIN, entry_issue_id(entry_id, kind))


async def test_no_rebind_before_the_silence_threshold(
    coordinator: MarstekDataUpdateCoordinator, manager: MagicMock
) -> None:
    """A dropped datagram must not replace the socket."""
    await _silent_polls(coordinator, REBIND_AFTER_SILENT_POLLS - 1)

    manager.async_rebind.assert_not_awaited()
    assert coordinator.rebind_total == 0


async def test_paused_poll_is_not_counted_as_silence(
    coordinator: MarstekDataUpdateCoordinator, manager: MagicMock
) -> None:
    """A poll skipped for a write sent no request, so it is not silence.

    The client raises ``MarstekNoResponse`` for this skip, the same exception
    it uses for a missing reply; counting it would make the integration call a
    device offline while its own write was in flight.
    """
    previous = coordinator.data
    coordinator.udp_client.is_polling_paused = MagicMock(return_value=True)

    assert await coordinator._async_update_data() is previous
    assert coordinator.silent_polls == 0
    manager.async_rebind.assert_not_awaited()


async def test_paused_poll_does_not_end_an_outage(
    coordinator: MarstekDataUpdateCoordinator,
) -> None:
    """A skip during a real outage must not make the device look recovered."""
    await _silent_polls(coordinator, 2)
    coordinator.udp_client.is_polling_paused = MagicMock(return_value=True)

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert coordinator.silent_polls == 2


async def test_six_silent_polls_rebind_and_a_probe_recovers(
    coordinator: MarstekDataUpdateCoordinator, manager: MagicMock
) -> None:
    """The rebind runs once, then a single request checks the new socket.

    The probe answered, so the poll returns the previous reading instead of
    raising and the next scheduled poll confirms the recovery.
    """
    await _silent_polls(coordinator, REBIND_AFTER_SILENT_POLLS - 1)
    previous = coordinator.data

    assert await coordinator._async_update_data() is previous

    manager.async_rebind.assert_awaited_once()
    coordinator.udp_client.get_device_info.assert_awaited_once()
    assert coordinator.silent_polls == 0
    assert coordinator.rebind_attempts == 0
    assert coordinator.rebind_total == 1
    assert coordinator.last_rebind_reason == "no response for 6 consecutive polls"
    assert coordinator.last_rebind_at is not None
    # A probe is not a full poll: keep a window before another automatic rebind.
    assert (
        coordinator.last_rebind_at + REBIND_RETRY_DELAYS[0]
        <= coordinator.next_rebind_at
        <= coordinator.last_rebind_at + REBIND_RETRY_DELAYS[0] + timedelta(seconds=1)
    )


async def test_failed_probe_waits_thirty_minutes_then_two_hours(
    coordinator: MarstekDataUpdateCoordinator, manager: MagicMock
) -> None:
    """Attempts 1 and 2 are followed by the documented quiet periods."""
    coordinator.udp_client.get_device_info = AsyncMock(side_effect=TimeoutError)
    await _silent_polls(coordinator, REBIND_AFTER_SILENT_POLLS)

    manager.async_rebind.assert_awaited_once()
    assert coordinator.rebind_attempts == 1
    assert coordinator.next_rebind_at == (
        coordinator.last_rebind_at + REBIND_RETRY_DELAYS[0]
    )

    # One second before the deadline the socket is left alone.
    coordinator.recovery._next_rebind_at = dt_util.utcnow() + timedelta(seconds=1)
    await _silent_polls(coordinator, 1)
    manager.async_rebind.assert_awaited_once()

    coordinator.recovery._next_rebind_at = dt_util.utcnow() - timedelta(seconds=1)
    await _silent_polls(coordinator, 1)
    assert manager.async_rebind.await_count == 2
    assert coordinator.next_rebind_at == (
        coordinator.last_rebind_at + REBIND_RETRY_DELAYS[1]
    )


async def test_third_failure_pauses_rebinding_and_slows_polling(
    coordinator: MarstekDataUpdateCoordinator,
    manager: MagicMock,
    hass: HomeAssistant,
) -> None:
    """After three unanswered ports the integration asks for a power cycle."""
    coordinator.udp_client.get_device_info = AsyncMock(side_effect=TimeoutError)
    await _silent_polls(coordinator, REBIND_AFTER_SILENT_POLLS)

    for _ in range(REBIND_MAX_ATTEMPTS - 1):
        coordinator.recovery._next_rebind_at = dt_util.utcnow() - timedelta(seconds=1)
        await _silent_polls(coordinator, 1)

    assert manager.async_rebind.await_count == REBIND_MAX_ATTEMPTS
    assert coordinator.rebind_cooldown_until is not None
    assert coordinator.next_rebind_at is None
    assert coordinator.update_interval == REBIND_BACKOFF_INTERVAL

    # Repairs carries the power-cycle advice as a persistent issue, and the
    # connection issue raised while the first polls failed is withdrawn: it
    # would only repeat the diagnosis with weaker advice.
    issue = _issue(hass, coordinator.config_entry.entry_id, ISSUE_REBIND_EXHAUSTED)
    assert issue is not None
    assert issue.translation_key == ISSUE_REBIND_EXHAUSTED
    assert issue.severity is ir.IssueSeverity.ERROR
    assert issue.is_persistent
    assert issue.translation_placeholders["host"] == DEVICE_IP
    assert (
        _issue(hass, coordinator.config_entry.entry_id, ISSUE_CONNECTION_LOST) is None
    )

    # Inside the pause nothing happens, even far past the silent threshold.
    manager.async_rebind.reset_mock()
    coordinator.recovery._next_rebind_at = None
    await _silent_polls(coordinator, 1)
    manager.async_rebind.assert_not_awaited()

    # Once the pause expires a fresh episode is allowed.
    coordinator.recovery._rebind_cooldown_until = dt_util.utcnow() - timedelta(
        seconds=1
    )
    await _silent_polls(coordinator, 1)
    manager.async_rebind.assert_awaited_once()
    assert coordinator.rebind_attempts == 1


async def test_unreachable_device_is_not_rebound(
    coordinator: MarstekDataUpdateCoordinator,
    manager: MagicMock,
    reachable: AsyncMock,
) -> None:
    """A device that does not answer ping is off; a new port cannot help."""
    reachable.return_value = False
    await _silent_polls(coordinator, REBIND_AFTER_SILENT_POLLS)

    manager.async_rebind.assert_not_awaited()
    assert coordinator.rebind_cooldown_until is None


async def test_daily_limit_stops_rebinding(
    coordinator: MarstekDataUpdateCoordinator, manager: MagicMock
) -> None:
    """Six rebinds in 24 hours is the ceiling, whatever the pauses allow."""
    now = dt_util.utcnow()
    coordinator.recovery._rebind_times = [
        now - timedelta(hours=index) for index in range(6)
    ]
    assert len(coordinator.recovery._rebind_times) == REBIND_DAILY_LIMIT

    await _silent_polls(coordinator, REBIND_AFTER_SILENT_POLLS)

    manager.async_rebind.assert_not_awaited()
    assert coordinator.rebind_cooldown_until is not None


async def test_a_successful_poll_clears_the_budget(
    coordinator: MarstekDataUpdateCoordinator, manager: MagicMock
) -> None:
    """Any good reading re-enables automatic rebinding and the fast interval."""
    coordinator.udp_client.get_device_info = AsyncMock(side_effect=TimeoutError)
    await _silent_polls(coordinator, REBIND_AFTER_SILENT_POLLS)
    assert coordinator.next_rebind_at is not None
    coordinator.update_interval = REBIND_BACKOFF_INTERVAL

    status = SimpleNamespace(manual_slots=None)
    coordinator.udp_client.get_device_status = AsyncMock(return_value=status)

    assert await coordinator._async_update_data() is status
    assert coordinator.rebind_attempts == 0
    assert coordinator.recovery._rebind_times == []
    assert coordinator.next_rebind_at is None
    assert coordinator.update_interval == SCAN_INTERVAL


async def test_manual_reconnect_resets_the_pause(
    coordinator: MarstekDataUpdateCoordinator,
    manager: MagicMock,
    hass: HomeAssistant,
) -> None:
    """The service path clears the budget, the pause and the Repairs issue."""
    coordinator.recovery._rebind_cooldown_until = dt_util.utcnow() + timedelta(hours=6)
    coordinator.recovery.raise_rebind_issue("test episode")
    coordinator.recovery._rebind_attempts = 3
    coordinator.update_interval = REBIND_BACKOFF_INTERVAL
    assert _issue(hass, coordinator.config_entry.entry_id, ISSUE_REBIND_EXHAUSTED)

    coordinator.async_note_manual_reconnect()

    assert coordinator.rebind_cooldown_until is None
    assert coordinator.rebind_attempts == 0
    assert coordinator.update_interval == SCAN_INTERVAL
    assert (
        _issue(hass, coordinator.config_entry.entry_id, ISSUE_REBIND_EXHAUSTED) is None
    )


async def test_adopting_a_client_switches_the_poll_target(
    coordinator: MarstekDataUpdateCoordinator,
) -> None:
    """Every listener updates its coordinator before the old socket closes."""
    new_client = MagicMock()

    coordinator.adopt_client(new_client)

    assert coordinator.udp_client is new_client


async def test_manager_replaces_the_socket_on_a_new_port(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The manager publishes, notifies and closes the old client in order."""
    old_client = _client_with_socket(30005)
    new_client = _client_with_socket(41234)
    third_client = _client_with_socket(51234)
    old_port = old_client._socket.getsockname()[1]
    new_port = new_client._socket.getsockname()[1]
    publish = MagicMock()
    listener = MagicMock()

    manager = MarstekUDPClientManager(hass, old_client, publish=publish)
    remove = manager.async_add_listener(listener)
    monkeypatch.setattr(
        "custom_components.marstek.helpers.async_create_udp_client",
        AsyncMock(return_value=new_client),
    )

    assert await manager.async_rebind("test") is True

    assert manager.client is new_client
    assert manager.source_port == new_port
    assert manager.source_port_history == (old_port, new_port)
    assert manager.rebind_count == 1
    assert manager.last_rebind_reason == "test"
    publish.assert_called_once_with(new_client)
    listener.assert_called_once_with(new_client)
    old_client.async_cleanup.assert_awaited_once()

    # A removed listener sees no further rebinds.
    remove()
    monkeypatch.setattr(
        "custom_components.marstek.helpers.async_create_udp_client",
        AsyncMock(return_value=third_client),
    )
    assert await manager.async_rebind("again") is True
    assert listener.call_count == 1


async def test_manager_keeps_the_client_when_no_socket_can_be_bound(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed rebind leaves the working socket in place."""
    client = _client_with_socket(30005)
    manager = MarstekUDPClientManager(hass, client)
    monkeypatch.setattr(
        "custom_components.marstek.helpers.async_create_udp_client",
        AsyncMock(side_effect=OSError(98, "Address already in use")),
    )

    assert await manager.async_rebind("test") is False
    assert manager.client is client
    assert manager.rebind_count == 0
    assert manager.last_rebind_error is not None
    client.async_cleanup.assert_not_awaited()


async def test_manager_shutdown_closes_the_current_client(hass: HomeAssistant) -> None:
    """Home Assistant stop releases the socket exactly once."""
    client = _client_with_socket(30005)
    manager = MarstekUDPClientManager(hass, client)

    await manager.async_shutdown()
    client.async_cleanup.assert_awaited_once()


async def test_ping_check_distinguishes_offline_from_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a real "no ICMP answer" may skip the rebind.

    A host without raw-socket privileges cannot run the check at all; that must
    read as "unknown", not as "device offline", or the recovery would silently
    never run on such an install.
    """
    import icmplib

    monkeypatch.setattr(
        icmplib,
        "async_ping",
        AsyncMock(return_value=SimpleNamespace(is_alive=True)),
    )
    assert await async_ping_host(DEVICE_IP) is True

    monkeypatch.setattr(
        icmplib,
        "async_ping",
        AsyncMock(return_value=SimpleNamespace(is_alive=False)),
    )
    assert await async_ping_host(DEVICE_IP) is False

    monkeypatch.setattr(icmplib, "async_ping", AsyncMock(side_effect=PermissionError))
    assert await async_ping_host(DEVICE_IP) is None


async def test_outage_check_attributes_dropped_replies_to_the_protocol(
    coordinator: MarstekDataUpdateCoordinator, hass: HomeAssistant
) -> None:
    """Replies that arrive but are dropped must not read as an offline device.

    This is the field failure the request-id wrap fixes: the firmware echoed
    only the low 16 bits, so every reply was discarded as unmatched while the
    device (and ping) looked healthy.
    """
    coordinator.udp_client.get_stats = MagicMock(
        return_value={
            "received": 17,
            "matched": 0,
            "unmatched": 17,
            "id_mismatch": 17,
            "last_sent_id": 68949,
            "last_echoed_id": 3413,
        }
    )

    await _silent_polls(coordinator, MAX_SILENT_POLLS)

    health = coordinator.connection_health
    assert health is not None
    assert health["layer"] == "protocol"
    assert health["ping"] is True
    assert health["silent_polls"] == MAX_SILENT_POLLS
    assert health["episode_replies"]["id_mismatch"] == 17
    assert "68949" in health["summary"]
    assert "3413" in health["summary"]

    # The Repairs issue carries the same verdict, including the reply counters.
    issue = _issue(hass, coordinator.config_entry.entry_id, ISSUE_CONNECTION_LOST)
    assert issue is not None
    assert issue.translation_key == ISSUE_CONNECTION_LOST
    assert issue.severity is ir.IssueSeverity.ERROR
    assert issue.is_persistent
    placeholders = issue.translation_placeholders
    assert placeholders["layer"] == "protocol"
    assert "68949" in placeholders["summary"]
    assert "last_sent_id=68949" in placeholders["replies"]
    assert "last_echoed_id=3413" in placeholders["replies"]
    assert issue.data["silent_polls"] == MAX_SILENT_POLLS


async def test_outage_check_names_an_offline_device(
    coordinator: MarstekDataUpdateCoordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed ICMP check wins over any reply accounting."""
    monkeypatch.setattr(
        "custom_components.marstek.connection_recovery.async_ping_host",
        AsyncMock(return_value=False),
    )
    coordinator.udp_client.get_stats = MagicMock(
        return_value={
            "received": 0,
            "matched": 0,
            "unmatched": 0,
            "id_mismatch": 0,
            "last_sent_id": None,
            "last_echoed_id": None,
        }
    )

    await _silent_polls(coordinator, MAX_SILENT_POLLS)

    assert coordinator.connection_health["layer"] == "device_offline"


async def test_outage_check_stays_unknown_without_reply_counters(
    coordinator: MarstekDataUpdateCoordinator, hass: HomeAssistant
) -> None:
    """A library without reply counters must not blame the device.

    The pinned aiomarstek release has no ``get_stats``, so the outage could be
    a protocol mismatch just as well as a silent device. Naming a layer there
    would repeat the guess this diagnosis exists to avoid.
    """
    coordinator.udp_client.get_stats = MagicMock(return_value=None)

    await _silent_polls(coordinator, MAX_SILENT_POLLS)

    health = coordinator.connection_health
    assert health is not None
    assert health["layer"] == "unknown"
    assert health["episode_replies"] is None

    issue = _issue(hass, coordinator.config_entry.entry_id, ISSUE_CONNECTION_LOST)
    assert issue is not None
    assert issue.translation_placeholders["layer"] == "unknown"
    assert "not reported" in issue.translation_placeholders["replies"]


async def test_outage_check_names_the_host_network_when_nothing_arrives(
    coordinator: MarstekDataUpdateCoordinator,
) -> None:
    """Ping answers but no UDP packet arrives: the host path is suspect."""
    coordinator.udp_client.get_stats = MagicMock(
        return_value={
            "received": 0,
            "matched": 0,
            "unmatched": 0,
            "id_mismatch": 0,
            "last_sent_id": None,
            "last_echoed_id": None,
        }
    )

    await _silent_polls(coordinator, MAX_SILENT_POLLS)

    assert coordinator.connection_health["layer"] == "ha_network"


async def test_an_ongoing_outage_warns_only_once(
    coordinator: MarstekDataUpdateCoordinator,
    manager: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A device that stays offline must not warn again on every poll.

    Only the poll that crosses ``MAX_SILENT_POLLS`` is news: it raises the
    Repairs issue. Every later poll repeats the same state and stays at debug,
    or a long outage of several devices would flood the log.
    """
    # The rebind fails, so the silence continues past its own threshold.
    manager.async_rebind = AsyncMock(return_value=False)
    caplog.set_level(logging.DEBUG, logger="custom_components.marstek.coordinator")

    await _silent_polls(coordinator, REBIND_AFTER_SILENT_POLLS + 2)

    levels = [
        record.levelno
        for record in caplog.records
        if "marking unavailable" in record.getMessage()
    ]
    assert levels == [logging.WARNING] + [logging.DEBUG] * 5


async def test_recovery_clears_the_outage_verdict(
    coordinator: MarstekDataUpdateCoordinator, hass: HomeAssistant
) -> None:
    """A successful poll forgets the verdict and withdraws the Repairs issue."""
    coordinator.udp_client.get_stats = MagicMock(
        return_value={
            "received": 0,
            "matched": 0,
            "unmatched": 0,
            "id_mismatch": 0,
            "last_sent_id": None,
            "last_echoed_id": None,
        }
    )
    await _silent_polls(coordinator, MAX_SILENT_POLLS)
    assert coordinator.connection_health is not None
    assert _issue(hass, coordinator.config_entry.entry_id, ISSUE_CONNECTION_LOST)

    coordinator.udp_client.get_device_status = AsyncMock(return_value=coordinator.data)
    await coordinator._async_update_data()

    assert coordinator.connection_health is None
    assert (
        _issue(hass, coordinator.config_entry.entry_id, ISSUE_CONNECTION_LOST) is None
    )


async def test_recovery_withdraws_a_persisted_issue(
    coordinator: MarstekDataUpdateCoordinator, hass: HomeAssistant
) -> None:
    """An issue raised before a restart has no in-memory flag to clear it.

    The registry persists issues across Home Assistant restarts, while the
    coordinator's per-episode flags start empty: the first good poll must
    delete the issue by id rather than trust its own memory.
    """
    entry_id = coordinator.config_entry.entry_id
    ir.async_create_issue(
        hass,
        DOMAIN,
        entry_issue_id(entry_id, ISSUE_CONNECTION_LOST),
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_CONNECTION_LOST,
        translation_placeholders={"host": DEVICE_IP},
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        entry_issue_id(entry_id, ISSUE_REBIND_EXHAUSTED),
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_REBIND_EXHAUSTED,
        translation_placeholders={"host": DEVICE_IP},
    )
    assert coordinator.recovery._connection_issue_raised is False
    assert coordinator.recovery._rebind_issue_raised is False

    coordinator.udp_client.get_device_status = AsyncMock(return_value=coordinator.data)
    await coordinator._async_update_data()

    assert _issue(hass, entry_id, ISSUE_CONNECTION_LOST) is None
    assert _issue(hass, entry_id, ISSUE_REBIND_EXHAUSTED) is None


async def test_unload_withdraws_both_issues(
    coordinator: MarstekDataUpdateCoordinator, hass: HomeAssistant
) -> None:
    """Removing the entry must not leave a repair that nothing can clear."""
    entry_id = coordinator.config_entry.entry_id
    coordinator.recovery.raise_connection_issue(
        {
            "checked_at": "2026-12-07T10:00:00+00:00",
            "layer": "device_offline",
            "summary": "no reply",
            "silent_polls": 3,
            "ping": False,
            "episode_replies": None,
        }
    )
    assert _issue(hass, entry_id, ISSUE_CONNECTION_LOST) is not None

    coordinator.async_clear_issues()

    assert _issue(hass, entry_id, ISSUE_CONNECTION_LOST) is None
    assert _issue(hass, entry_id, ISSUE_REBIND_EXHAUSTED) is None


def _broadcast_reply(mac: str, ip: str) -> dict[str, object]:
    """A discovery reply shaped like the device's GetDevice result."""
    return {
        "id": 7,
        "src": f"VNSE3-0-{mac}",
        "result": {
            "device": "Venus E",
            "ver": 151,
            "ble_mac": mac,
            "wifi_mac": "02:00:00:00:00:01",
            "wifi_name": "test",
            "ip": ip,
        },
    }


async def test_silent_poll_recovers_a_moved_device(
    coordinator: MarstekDataUpdateCoordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A device that answers at a new address is repointed without a reload wait.

    This is the Ethernet/Wi-Fi switch: the cached address goes silent, the
    broadcast still finds the device by its stable id, and the entry is
    updated (plus reloaded) so every component follows.
    """
    coordinator.udp_client.send_broadcast_request = AsyncMock(
        return_value=[_broadcast_reply("rebind-device", "192.168.01.77")]
    )
    schedule_reload = MagicMock()
    monkeypatch.setattr(
        coordinator.hass.config_entries, "async_schedule_reload", schedule_reload
    )
    previous = coordinator.data

    assert await coordinator._async_update_data() is previous

    entry = coordinator.config_entry
    assert entry.data[CONF_HOST] == "192.168.1.77"
    assert coordinator.device_ip == "192.168.1.77"
    assert coordinator.silent_polls == 0
    schedule_reload.assert_called_once_with(entry.entry_id)


async def test_address_recovery_is_rate_limited(
    coordinator: MarstekDataUpdateCoordinator,
) -> None:
    """An offline device must not trigger a broadcast on every poll."""
    broadcast = AsyncMock(return_value=[])
    coordinator.udp_client.send_broadcast_request = broadcast

    await _silent_polls(coordinator, 2)

    broadcast.assert_awaited_once()


async def test_setup_recovers_a_moved_device(
    coordinator: MarstekDataUpdateCoordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale address on restart is replaced before setup fails."""
    monkeypatch.setattr("custom_components.marstek.helpers.DEVICE_INFO_ATTEMPTS", 1)
    # The clock timers would otherwise outlive the test.
    coordinator.clock.async_setup = AsyncMock()
    device_info = SimpleNamespace(stable_id="rebind-device", device_type="Venus E")
    coordinator.udp_client.get_device_info = AsyncMock(
        side_effect=[TimeoutError("old address"), device_info]
    )
    coordinator.udp_client.send_broadcast_request = AsyncMock(
        return_value=[_broadcast_reply("rebind-device", "192.168.1.77")]
    )

    await coordinator._async_setup()

    assert coordinator.config_entry.data[CONF_HOST] == "192.168.1.77"
    assert coordinator.device_ip == "192.168.1.77"
    assert coordinator.device_info is device_info
