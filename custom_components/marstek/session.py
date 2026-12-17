"""Serialised exchange lane for one Marstek device.

The device answers one request at a time and silently drops a request that
arrives while it is still working on the previous one, so every exchange has
to be at least :data:`DEVICE_QUIET_GAP` after the last reply and no two
exchanges may overlap. Polling, writes, clock sync and the rebind probe all
need both rules, which is why the client, the lock and the timestamp of the
last exchange live together here instead of each caller re-implementing the
same three lines.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from time import monotonic
from typing import TypeVar

from aiomarstek import DEVICE_QUIET_GAP, MarstekUDPClient

from .helpers import MarstekUDPClientManager

_T = TypeVar("_T")


class DeviceSession:
    """The UDP client plus the rules that serialise its use."""

    def __init__(
        self,
        client: MarstekUDPClient,
        manager: MarstekUDPClientManager | None,
        device_ip: str,
        device_port: int,
    ) -> None:
        """Bind the session to one device and one client."""
        self.client = client
        # Owns the shared client and can replace it with a socket on a new
        # local port; None in unit tests and when the integration was set up
        # without its manager, which disables automatic rebinding.
        self.manager = manager
        self.device_ip = device_ip
        self.device_port = device_port
        # Serialises this device's whole exchange against every other caller.
        # The client library serialises individual requests, which is not
        # enough: a write that starts right after a poll round ends is sent
        # inside the device's quiet gap and is dropped without an error.
        self._lock = asyncio.Lock()
        # When the device last answered. The quiet gap is measured from the
        # end of the exchange, because that is when the device starts
        # handling the next request.
        self.last_exchange_at: float | None = None

    @property
    def source_port(self) -> int | None:
        """Return the UDP source port the device currently answers."""
        manager = self.manager
        return manager.source_port if manager is not None else None

    @property
    def source_port_history(self) -> tuple[int, ...]:
        """Return the source ports used by the shared client, oldest first."""
        manager = self.manager
        return manager.source_port_history if manager is not None else ()

    @asynccontextmanager
    async def locked(self) -> AsyncIterator[None]:
        """Hold the device for a sequence of exchanges.

        A multi-request sequence (read the clock, correct it, read it back)
        must keep its requests together: releasing the lock between them would
        let a poll slip in and reset the quiet gap the next request depends on.
        """
        async with self._lock:
            yield

    async def request(
        self,
        call: Callable[..., Awaitable[_T]],
        /,
        *args: object,
        **kwargs: object,
    ) -> _T:
        """Wait out the quiet gap, run one exchange, and record its end.

        The caller must hold :meth:`locked`; the gap has to be measured and
        spent inside that critical section, otherwise a poll that finishes
        mid-wait moves the timestamp and the request leaves inside the gap.
        The timestamp is recorded in ``finally`` so a failed exchange also
        counts as the device having been busy until it timed out.
        """
        await self._wait_quiet_gap()
        try:
            return await call(*args, **kwargs)
        finally:
            self.last_exchange_at = monotonic()

    def note_exchange(self) -> None:
        """Record an exchange that did not run through :meth:`request`."""
        self.last_exchange_at = monotonic()

    def polling_paused(self) -> bool:
        """Return whether the client holds polls for an in-flight write.

        The library raises ``MarstekNoResponse`` for a skipped poll, the same
        exception it uses for a silent device. A skipped poll sent no request,
        so it says nothing about reachability and must not be counted as
        silence.
        """
        checker = getattr(self.client, "is_polling_paused", None)
        if not callable(checker):
            return False
        try:
            return bool(checker(self.device_ip))
        except Exception:  # noqa: BLE001 - a guard must never break a poll
            return False

    def adopt(self, client: MarstekUDPClient) -> None:
        """Use ``client`` for the following exchanges."""
        self.client = client

    async def _wait_quiet_gap(self) -> None:
        """Wait until the device has finished the previous request."""
        if self.last_exchange_at is None:
            return
        remaining = DEVICE_QUIET_GAP - (monotonic() - self.last_exchange_at)
        if remaining > 0:
            await asyncio.sleep(remaining)
