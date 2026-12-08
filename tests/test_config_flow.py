"""Config flow tests for the Marstek integration."""

from __future__ import annotations

import errno
import logging
from collections.abc import Generator
from unittest.mock import MagicMock

import pytest
from aiomarstek import DEFAULT_UDP_PORT, MarstekDeviceInfo
from homeassistant import config_entries
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_MAC, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.marstek import helpers
from custom_components.marstek.const import DOMAIN
from custom_components.marstek.coordinator import MARSTEK_UDP_CLIENT

DEVICE_IP = "192.168.1.50"
DEVICE_MAC = "AA:BB:CC:DD:EE:FF"


@pytest.fixture(autouse=True)
def fast_device_info_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not wait the real 2 s between device-info attempts in tests."""
    monkeypatch.setattr("custom_components.marstek.helpers.DEVICE_INFO_RETRY_DELAY", 0)


def make_device(**overrides: object) -> MarstekDeviceInfo:
    """Build a normalized Marstek device info record."""
    fields: dict[str, object] = {
        "id": 1,
        "device_type": "Venus E",
        "version": "1.2.3",
        "wifi_name": "HomeWiFi",
        "ip": DEVICE_IP,
        "wifi_mac": "11:22:33:44:55:66",
        "ble_mac": "66:55:44:33:22:11",
        "mac": DEVICE_MAC,
    }
    fields.update(overrides)
    return MarstekDeviceInfo(**fields)  # type: ignore[arg-type]


class FakeUDPClient:
    """Offline stand-in for the Marstek UDP client."""

    def __init__(self) -> None:
        self.discover_result: list[MarstekDeviceInfo] = []
        self.device: MarstekDeviceInfo | None = None
        self.discover_error: Exception | None = None
        self.info_error: Exception | None = None
        self.requested_ips: list[str] = []

    async def discover_devices(
        self, use_cache: bool = False
    ) -> list[MarstekDeviceInfo]:
        """Return the configured discovery result or raise."""
        if self.discover_error is not None:
            raise self.discover_error
        return list(self.discover_result)

    async def get_device_info(
        self, device_ip: str, *, port: int | None = None, timeout: float = 5.0
    ) -> MarstekDeviceInfo:
        """Return the configured device or raise."""
        self.requested_ips.append(device_ip)
        if self.info_error is not None:
            raise self.info_error
        assert self.device is not None
        return self.device

    async def async_cleanup(self) -> None:
        """No-op cleanup."""


@pytest.fixture
def client(hass: HomeAssistant) -> Generator[FakeUDPClient]:
    """Inject a fake UDP client shared by the config flow."""
    fake = FakeUDPClient()
    hass.data[MARSTEK_UDP_CLIENT] = fake
    yield fake


async def _start_user_flow(hass: HomeAssistant) -> config_entries.ConfigFlowResult:
    """Start a config flow from the user source."""
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def _advance_to_manual(
    hass: HomeAssistant, result: config_entries.ConfigFlowResult
) -> config_entries.ConfigFlowResult:
    """Navigate the user menu into the manual step."""
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "manual"}
    )


async def test_user_step_shows_menu(hass: HomeAssistant) -> None:
    """The user step offers discover and manual options."""
    result = await _start_user_flow(hass)
    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "user"
    assert set(result["menu_options"]) == {"discover", "manual"}


async def test_manual_flow_creates_entry(
    hass: HomeAssistant, client: FakeUDPClient
) -> None:
    """A valid manual host/port input creates a config entry."""
    device = make_device()
    client.device = device

    result = await _start_user_flow(hass)
    result = await _advance_to_manual(hass, result)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "manual"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: device.ip, CONF_PORT: DEFAULT_UDP_PORT},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY

    entry = result["result"]
    assert entry.unique_id == DEVICE_MAC
    assert entry.data[CONF_HOST] == DEVICE_IP
    assert entry.data[CONF_MAC] == DEVICE_MAC
    assert entry.data["device_type"] == "Venus E"
    assert entry.data["version"] == "1.2.3"
    assert entry.data[CONF_PORT] == DEFAULT_UDP_PORT


async def test_manual_flow_normalizes_zero_padded_device_ip(
    hass: HomeAssistant, client: FakeUDPClient
) -> None:
    """A padded address from the device is stored and titled in canonical form."""
    device = make_device(ip="192.168.01.50")
    client.device = device

    result = await _start_user_flow(hass)
    result = await _advance_to_manual(hass, result)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "192.168.1.50", CONF_PORT: DEFAULT_UDP_PORT}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY

    entry = result["result"]
    assert entry.data[CONF_HOST] == DEVICE_IP
    assert entry.title == "Marstek Venus E v1.2.3 (192.168.1.50)"


async def test_manual_flow_timeout(
    hass: HomeAssistant, client: FakeUDPClient, caplog: pytest.LogCaptureFixture
) -> None:
    """A device that never answers reports timeout, keeps the input and logs it."""
    caplog.set_level(logging.WARNING)
    client.info_error = TimeoutError()

    result = await _start_user_flow(hass)
    result = await _advance_to_manual(hass, result)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: DEVICE_IP, CONF_PORT: 30000}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "timeout"}

    # The form comes back with the address that failed, not empty fields.
    defaults = result["data_schema"]({})
    assert defaults[CONF_HOST] == DEVICE_IP
    assert defaults[CONF_PORT] == DEFAULT_UDP_PORT

    assert f"GetDevice to {DEVICE_IP}:30000 failed" in caplog.text
    assert "TimeoutError" in caplog.text


async def test_manual_flow_network_error(
    hass: HomeAssistant, client: FakeUDPClient
) -> None:
    """A socket/network failure reports network_error, not a generic timeout."""
    client.info_error = OSError("Network is unreachable")

    result = await _start_user_flow(hass)
    result = await _advance_to_manual(hass, result)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: DEVICE_IP}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "network_error"}


async def test_manual_flow_port_in_use(
    hass: HomeAssistant, client: FakeUDPClient
) -> None:
    """A bind conflict is reported as port_in_use, not as a network failure."""
    client.info_error = OSError(errno.EADDRINUSE, "Address already in use")

    result = await _start_user_flow(hass)
    result = await _advance_to_manual(hass, result)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: DEVICE_IP}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "port_in_use"}


async def test_manual_flow_invalid_response(
    hass: HomeAssistant, client: FakeUDPClient
) -> None:
    """A reply that carries no device information reports invalid_response."""
    client.info_error = TypeError()

    result = await _start_user_flow(hass)
    result = await _advance_to_manual(hass, result)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: DEVICE_IP}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_response"}


async def test_manual_flow_unsupported_device(
    hass: HomeAssistant, client: FakeUDPClient
) -> None:
    """An unsupported device type is rejected."""
    client.device = make_device(device_type="Venus C")

    result = await _start_user_flow(hass)
    result = await _advance_to_manual(hass, result)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: DEVICE_IP}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "unsupported_device"}


async def test_manual_flow_aborts_duplicate_host(
    hass: HomeAssistant, client: FakeUDPClient
) -> None:
    """A host that is already configured aborts the flow."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: DEVICE_IP})
    entry.add_to_hass(hass)

    client.device = make_device()

    result = await _start_user_flow(hass)
    result = await _advance_to_manual(hass, result)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: DEVICE_IP}
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_manual_flow_repairs_existing_entry_host(
    hass: HomeAssistant, client: FakeUDPClient
) -> None:
    """Re-adding a known device stores the canonical address, not the padding.

    This is the Ethernet case: the entry still points at the old address and
    the device now reports ``192.168.03.60``, so a manual setup for the real
    address must leave the entry usable.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DEVICE_MAC,
        data={CONF_HOST: "192.168.1.25"},
    )
    entry.add_to_hass(hass)
    client.device = make_device(ip="192.168.01.50")

    result = await _start_user_flow(hass)
    result = await _advance_to_manual(hass, result)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: DEVICE_IP}
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == DEVICE_IP


async def test_discover_flow_selects_device(
    hass: HomeAssistant, client: FakeUDPClient
) -> None:
    """Discovery yields a device list and selecting one creates an entry."""
    device = make_device()
    client.discover_result = [device]
    client.device = device

    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "discover"}
    )
    # The fake discovery resolves synchronously, so the flow advances straight
    # through the progress step into the discovery results form.
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "discovery_done"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DEVICE: "0"}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == DEVICE_MAC


async def test_discover_flow_probes_the_canonical_host(
    hass: HomeAssistant, client: FakeUDPClient
) -> None:
    """A padded discovery address must not be used as the unicast target."""
    device = make_device(ip="192.168.03.60")
    client.discover_result = [device]
    client.device = device

    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "discover"}
    )
    assert result["step_id"] == "discovery_done"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DEVICE: "0"}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert client.requested_ips == ["192.168.3.60"]
    assert result["result"].data[CONF_HOST] == "192.168.3.60"


async def test_udp_client_uses_an_ephemeral_local_port(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listen port is a kernel-assigned port, so UDP 30000 cannot block setup."""
    captured: dict[str, object] = {}

    class FakeSocket:
        def getsockname(self) -> tuple[str, int]:
            return ("0.0.0.0", 41234)  # noqa: S104

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)
            self._socket = FakeSocket()

        async def async_setup(self) -> None:
            return None

        async def async_cleanup(self) -> None:
            return None

        def set_broadcast_addresses(self, addresses: list[str]) -> None:
            captured["broadcast_addresses"] = addresses

    async def fake_broadcast(_hass: HomeAssistant) -> list[str]:
        return []

    monkeypatch.setattr(helpers, "MarstekUDPClient", FakeClient)
    # Probing for a free port would open a real socket, which the test harness
    # blocks; the concrete value is what matters here.
    monkeypatch.setattr(helpers, "_allocate_local_port", lambda: 41234)
    monkeypatch.setattr(
        helpers.network, "async_get_ipv4_broadcast_addresses", fake_broadcast
    )

    client = await helpers.async_create_udp_client(hass)
    assert isinstance(client, FakeClient)
    # A concrete port (not 0) so it can be logged and compared across rebinds.
    assert captured["local_port"] == 41234


async def test_udp_client_retries_another_port_when_bind_fails(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A port taken between allocation and bind must not fail integration setup."""
    ports = iter([40001, 40002])
    bound: list[int] = []

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            self.local_port = kwargs["local_port"]
            self._socket = None

        async def async_setup(self) -> None:
            if self.local_port == 40001:
                raise OSError(errno.EADDRINUSE, "Address already in use")
            bound.append(self.local_port)

        async def async_cleanup(self) -> None:
            return None

        def set_broadcast_addresses(self, addresses: list[str]) -> None:
            return None

    async def fake_broadcast(_hass: HomeAssistant) -> list[str]:
        return []

    monkeypatch.setattr(helpers, "MarstekUDPClient", FakeClient)
    monkeypatch.setattr(helpers, "_allocate_local_port", lambda: next(ports))
    monkeypatch.setattr(
        helpers.network, "async_get_ipv4_broadcast_addresses", fake_broadcast
    )

    client = await helpers.async_create_udp_client(hass)
    assert isinstance(client, FakeClient)
    assert bound == [40002]


async def test_reconfigure_updates_the_existing_entry(
    hass: HomeAssistant, client: FakeUDPClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reconfiguring points the same entry at the device's new address.

    This is the manual path for a device that moved: a new DHCP lease after
    switching between Wi-Fi and Ethernet. The entry, entity ids and history
    must survive, so the flow updates this entry instead of adding a new one.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DEVICE_MAC,
        title="Marstek Venus E v1.2.3 (192.168.1.25)",
        data={CONF_HOST: "192.168.1.25", CONF_PORT: DEFAULT_UDP_PORT},
    )
    entry.add_to_hass(hass)
    client.device = make_device(ip="192.168.01.50")
    schedule_reload = MagicMock()
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", schedule_reload)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["data_schema"]({})[CONF_HOST] == "192.168.1.25"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "192.168.1.50", CONF_PORT: DEFAULT_UDP_PORT}
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == DEVICE_IP
    assert entry.title == "Marstek Venus E v1.2.3 (192.168.1.50)"
    schedule_reload.assert_called_once_with(entry.entry_id)


async def test_reconfigure_rejects_another_device(
    hass: HomeAssistant, client: FakeUDPClient
) -> None:
    """An address that belongs to a different device must not be accepted."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DEVICE_MAC,
        data={CONF_HOST: "192.168.1.25", CONF_PORT: DEFAULT_UDP_PORT},
    )
    entry.add_to_hass(hass)
    client.device = make_device(mac="FF:EE:DD:CC:BB:AA")

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: DEVICE_IP}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "device_mismatch"}
    assert entry.data[CONF_HOST] == "192.168.1.25"
