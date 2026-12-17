"""Helpers for the Marstek integration."""

from __future__ import annotations

import asyncio
import errno
import logging
import socket
from collections.abc import Callable
from datetime import datetime

from aiomarstek import (
    DEFAULT_UDP_PORT,
    REQUEST_QUIET_GAP,
    MarstekDeviceInfo,
    MarstekUDPClient,
    command_builder,
    normalize_ip_address,
)
from homeassistant.components import network
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)


# A device that moved (DHCP lease after switching between Ethernet and Wi-Fi)
# still answers a discovery broadcast in milliseconds. Recovery therefore does
# not need the 10 s window used for a first-time scan of a busy network.
FAST_DISCOVERY_TIMEOUT = 3.0


def describe_exchange_error(err: Exception) -> str:
    """Return a short, user-facing cause for a failed device exchange.

    The exception text itself stays out of the message (it can carry socket
    details), but the class tells a silent device from a network error or a
    reply that was not a Marstek response.
    """
    if isinstance(err, TimeoutError):
        return "no response"
    if isinstance(err, OSError):
        return "network error"
    if isinstance(err, TypeError):
        return "invalid response"
    return type(err).__name__


async def async_find_device_ip(
    udp_client: MarstekUDPClient,
    unique_id: str | None,
    *,
    timeout: float = FAST_DISCOVERY_TIMEOUT,
) -> str | None:
    """Return the device's current canonical address, or None.

    Best-effort lookup by stable hardware id: broadcast once and match the
    reply against ``unique_id``. Broadcast replies are not source-verified, so
    this still works when unicast to the cached address is what went silent.
    The payload address is normalized because Ethernet firmware pads octets.
    """
    if not unique_id:
        return None
    try:
        responses = await udp_client.send_broadcast_request(
            command_builder.discover(), timeout=timeout
        )
    except Exception as err:  # noqa: BLE001 - recovery must never break a poll
        _LOGGER.debug("Address discovery failed: %s: %s", type(err).__name__, err)
        return None
    for response in responses:
        result = response.get("result") if isinstance(response, dict) else None
        if not isinstance(result, dict):
            continue
        info = MarstekDeviceInfo.from_response(result)
        if info.stable_id != unique_id:
            continue
        discovered = normalize_ip_address(info.ip)
        if discovered:
            return discovered
    return None


# A Marstek device drops a request outright now and then: packets that left the
# host unanswered were captured on the wire, with RSSI around -39 dB and 0 %
# ICMP loss, so the loss happens inside the device, not on the network. Probing
# the device once and treating a silence as "not reachable" therefore fails on a
# single lost datagram, which sends the whole config entry into setup-retry. The
# extra attempts ride out an isolated drop without hiding a device that is
# really offline.
DEVICE_INFO_ATTEMPTS = 3
DEVICE_INFO_RETRY_DELAY = 2.0

# How many kernel-assigned ports are tried before falling back to "let the
# kernel pick on bind". The window between the probe bind and the client bind is
# microseconds, so one retry is already generous; three keeps a busy host from
# turning that race into a failed setup.
LOCAL_PORT_ATTEMPTS = 3

# Keep the last few source ports in diagnostics so a support report shows the
# sequence (e.g., 30005 -> 41234) without scraping the log.
SOURCE_PORT_HISTORY = 5

# A Marstek device echoes the JSON-RPC id through a 16-bit field: a request
# carrying {"id": 68951} is answered with {"id": 3415}, i.e. the request id
# modulo 65536 (captured on the wire, one reply per request). The client
# library keys its pending replies by the id it sent and drops a reply whose id
# it does not know, without an error, so once the library's process-wide
# counter passes 65535 every reply is discarded: the device looks permanently
# silent while it still answers ping, other source ports and other hosts. Keep
# the counter inside the range the firmware can echo back. There are never more
# than a handful of requests in flight, so wrapping cannot collide with a live
# one.
DEVICE_REQUEST_ID_LIMIT = 65535


def _next_request_id() -> int:
    """Return the next request id inside the range the device echoes back."""
    command_builder._request_id = (
        command_builder._request_id % DEVICE_REQUEST_ID_LIMIT + 1
    )
    return command_builder._request_id


def install_request_id_wrap() -> None:
    """Make the client library hand out ids the firmware can echo.

    ``aiomarstek`` before 0.2.9 increments a process-wide counter for the
    lifetime of Home Assistant, so a long-running install eventually crosses
    65535 and every poll starts timing out with the device alive and
    answering. Replacing the generator is the only place the integration can
    enforce the limit in that version: the library builds the id inside
    ``build_command`` and offers no hook. From 0.2.9 the library wraps the id
    itself and exports ``REQUEST_ID_LIMIT``, so this stands down and the
    replacement can be deleted with the next dependency bump. Idempotent, so
    every client creation can call it.
    """
    if hasattr(command_builder, "REQUEST_ID_LIMIT"):
        return
    if command_builder.get_next_request_id is _next_request_id:
        return
    command_builder.get_next_request_id = _next_request_id
    _LOGGER.debug(
        "Marstek request ids are wrapped at %d so the device can echo them",
        DEVICE_REQUEST_ID_LIMIT,
    )


def _allocate_local_port() -> int:
    """Return a free UDP port, without keeping it bound.

    Binding to port 0 and reading the assigned port gives the integration a
    known source port to log, label and compare across rebinds. The probe
    socket is closed straight away; if another process grabs the port before
    the client binds it, ``async_create_udp_client`` retries with a new one.
    Returns 0 when the probe itself is unavailable, which lets the kernel pick
    on bind: the port is then read back from the client for logging.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            # Binding all interfaces is deliberate: the client receives replies
            # on whichever interface the request left through.
            probe.bind(("0.0.0.0", 0))  # noqa: S104
            return int(probe.getsockname()[1])
    except (OSError, RuntimeError) as err:
        # RuntimeError covers environments that forbid opening sockets while
        # still letting the client library bind through its own socket factory.
        _LOGGER.debug("Could not probe for a free UDP port (%s); using port 0", err)
        return 0


def client_source_port(client: MarstekUDPClient) -> int | None:
    """Return the port the client's socket is bound to, when it is known.

    The library exposes no accessor, and the port is what a user needs to see:
    a Marstek device answers the source port it received a request from, so a
    stuck device session is tied to exactly this number.
    """
    sock = getattr(client, "_socket", None)
    getsockname = getattr(sock, "getsockname", None)
    if getsockname is None:
        return None
    try:
        port = getsockname()[1]
    except OSError, IndexError, TypeError:
        return None
    # A mock or an unexpected socket object must not turn into a fake port.
    return port if isinstance(port, int) else None


async def async_get_device_info(
    client: MarstekUDPClient, host: str, *, port: int | None = None
) -> MarstekDeviceInfo:
    """Fetch device information, retrying an isolated dropped request."""
    last_err: Exception = TimeoutError(f"No response from {host}")
    for attempt in range(DEVICE_INFO_ATTEMPTS):
        if attempt:
            await asyncio.sleep(DEVICE_INFO_RETRY_DELAY)
        try:
            return await client.get_device_info(host, port=port)
        except (TimeoutError, OSError, TypeError) as err:
            last_err = err
            # The last failure is what the config flow shows; log it at warning
            # level with the address and the exception type so a user can tell
            # a silent device from a network error or an invalid reply. Earlier
            # attempts stay at info, and no traceback is attached: this runs on
            # every setup retry while a device is offline.
            final = attempt + 1 == DEVICE_INFO_ATTEMPTS
            log = _LOGGER.warning if final else _LOGGER.info
            log(
                "GetDevice to %s:%s failed (attempt %d/%d): %s: %s",
                host,
                port or DEFAULT_UDP_PORT,
                attempt + 1,
                DEVICE_INFO_ATTEMPTS,
                type(err).__name__,
                err,
            )
    raise last_err


async def async_create_udp_client(hass: HomeAssistant) -> MarstekUDPClient:
    """Create a configured UDP client for this Home Assistant instance.

    The request quiet gap is enabled because field logs show Marstek
    devices silently dropping a request that arrives moments after their
    previous response; spacing requests keeps the device answering.

    The device port (default 30000) is independent of the port this client
    listens on: a device replies to the source port it received the request
    from. The client binds a concrete ephemeral port instead of UDP 30000 so
    another Home Assistant instance, an add-on or any other process holding
    30000 cannot keep the integration from starting (the previous fixed bind
    surfaced as ``EADDRINUSE`` with no usable UI hint), and so the bound port
    is known and logged.

    Binding a concrete port also matters for recovery: a Marstek device can
    stop answering one (source IP, source port) session for hours while it
    still answers every other port. Replacing this client with a new one while
    the old socket is still open guarantees the kernel cannot hand out the same
    port again, which is what makes the rebind escape the stuck session.

    The request id wrap is installed before the client can send anything: an id
    above 65535 is echoed truncated and every reply is then dropped (see
    :func:`install_request_id_wrap`).
    """
    install_request_id_wrap()
    addresses = await network.async_get_ipv4_broadcast_addresses(hass)
    # The last attempt lets the kernel pick on bind, so a host where the probe
    # port is always stolen still starts (the actual port is then read back).
    for attempt in range(LOCAL_PORT_ATTEMPTS + 1):
        local_port = _allocate_local_port() if attempt < LOCAL_PORT_ATTEMPTS else 0
        client = MarstekUDPClient(
            min_request_gap=REQUEST_QUIET_GAP, local_port=local_port
        )
        try:
            await client.async_setup()
        except OSError as err:
            await client.async_cleanup()
            if err.errno != errno.EADDRINUSE:
                raise
            _LOGGER.debug(
                "Local UDP port %s was taken between allocation and bind: %s",
                local_port,
                err,
            )
            continue
        except TimeoutError, TypeError:
            await client.async_cleanup()
            raise

        client.set_broadcast_addresses([str(address) for address in addresses])
        _LOGGER.info(
            "Marstek UDP client bound to 0.0.0.0:%s",
            client_source_port(client) or local_port,
        )
        return client

    raise OSError(
        errno.EADDRINUSE,
        "Could not bind a local UDP socket for the Marstek integration",
    )


async def async_ping_host(host: str, *, timeout: float = 2.0) -> bool | None:
    """Return whether ``host`` answers ICMP, or None when that is unknown.

    Used to tell a device that is gone (pull the plug, reboot) from one that is
    up but has stopped answering the integration's UDP source port. ``None``
    means the check itself was unavailable -- ``icmplib`` needs raw-socket
    privileges that a Home Assistant Core install may not grant -- and callers
    must treat that as "cannot rule the device out", not as "offline".
    """
    try:
        from icmplib import async_ping  # type: ignore[import-untyped]
    except ImportError:  # pragma: no cover - icmplib ships with Home Assistant
        _LOGGER.debug("icmplib is not available; skipping the ICMP reachability check")
        return None
    try:
        result = await async_ping(host, count=1, timeout=timeout, privileged=None)
    except Exception as err:  # noqa: BLE001 - any failure means "unknown"
        _LOGGER.debug(
            "ICMP check for %s failed (%s); assuming it is reachable",
            host,
            type(err).__name__,
        )
        return None
    return bool(result.is_alive)


class MarstekUDPClientManager:
    """Owns the shared UDP client and replaces it to escape a stuck session.

    A Marstek device keeps a UDP session keyed by the source address it saw. In
    the field one device stopped answering ``(HA IP, 30005)`` for hours while it
    answered every other source port immediately; ping kept succeeding and no
    reply ever reached the host. Reopening the socket on the same port cannot
    fix that, and restarting Home Assistant could. This manager rebuilds the
    client on a new port instead, and hands it to every coordinator so all
    devices continue through one socket.

    The policy (when to rebind, how often) lives in the coordinator, which is
    the only place that knows how long its own device has been silent.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        client: MarstekUDPClient,
        *,
        publish: Callable[[MarstekUDPClient], None] | None = None,
    ) -> None:
        self.hass = hass
        self._client = client
        self._publish = publish
        self._lock = asyncio.Lock()
        self._listeners: list[Callable[[MarstekUDPClient], None]] = []
        self._rebind_count = 0
        self._source_ports: list[int] = []
        self.last_rebind_at: datetime | None = None
        self.last_rebind_reason: str | None = None
        self.last_rebind_error: str | None = None
        self._remember_port(client)

    def _remember_port(self, client: MarstekUDPClient) -> None:
        """Record the client's source port, keeping the newest few."""
        port = client_source_port(client)
        if port is None:
            return
        self._source_ports.append(port)
        del self._source_ports[:-SOURCE_PORT_HISTORY]

    @property
    def client(self) -> MarstekUDPClient:
        """Return the client every coordinator should poll through."""
        return self._client

    @property
    def source_port(self) -> int | None:
        """Return the port the current client is bound to."""
        return client_source_port(self._client)

    @property
    def source_port_history(self) -> tuple[int, ...]:
        """Return the source ports used, oldest first."""
        return tuple(self._source_ports)

    @property
    def rebind_count(self) -> int:
        """Return how many times the socket was replaced."""
        return self._rebind_count

    def async_add_listener(
        self, listener: Callable[[MarstekUDPClient], None]
    ) -> Callable[[], None]:
        """Call ``listener`` with every newly created client.

        Returns an unsubscribe callable, so a config entry can drop its
        coordinator when it unloads.
        """
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    async def async_rebind(self, reason: str) -> bool:
        """Replace the client with one bound to a new local port.

        The new client is created before the old one is closed, so the kernel
        cannot reuse the port the device has stopped answering. Listeners are
        updated before the old socket is released so no poll starts on a
        closed client. Returns False when the new socket could not be bound;
        the current client then stays in place and keeps working.
        """
        async with self._lock:
            old_client = self._client
            old_port = client_source_port(old_client)
            try:
                new_client = await async_create_udp_client(self.hass)
            except (TimeoutError, OSError, TypeError) as err:
                self.last_rebind_error = f"{type(err).__name__}: {err}"
                _LOGGER.warning(
                    "Could not rebind the Marstek UDP client (%s); keeping "
                    "the socket on port %s: %s",
                    reason,
                    old_port,
                    err,
                )
                return False

            self._client = new_client
            self._rebind_count += 1
            self.last_rebind_at = dt_util.utcnow()
            self.last_rebind_reason = reason
            self.last_rebind_error = None
            self._remember_port(new_client)
            new_port = client_source_port(new_client)
            if self._publish is not None:
                self._publish(new_client)
            for listener in list(self._listeners):
                listener(new_client)
            _LOGGER.warning(
                "Marstek UDP client rebound (source port %s -> %s): %s",
                old_port,
                new_port,
                reason,
            )

            try:
                await old_client.async_cleanup()
            except Exception:  # the new client already works
                _LOGGER.exception("Could not clean up the previous Marstek UDP client")
            return True

    async def async_shutdown(self) -> None:
        """Close the current client when Home Assistant stops."""
        async with self._lock:
            self._listeners.clear()
            await self._client.async_cleanup()
