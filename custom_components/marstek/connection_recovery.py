"""Connection recovery for one Marstek device.

A Marstek device can move to a new address (Ethernet/Wi-Fi switch), ignore one
(source IP, source port) session for hours while answering every other port, or
simply be off. The three cases need different actions, so this module owns the
address rediscovery, the UDP rebind budget, the outage diagnosis and the Repairs
issues that report them. The poll loop asks it what to try; it never polls.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING, Any, Final

from homeassistant.const import CONF_HOST
from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .const import DOMAIN, SCAN_INTERVAL
from .helpers import (
    FAST_DISCOVERY_TIMEOUT,
    async_find_device_ip,
    async_ping_host,
)
from .session import DeviceSession

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# Address recovery. A device that switches between Ethernet and Wi-Fi gets a
# new DHCP lease while its hardware id stays the same, so the cached address
# goes silent although the device is online. One broadcast finds it by stable
# id. The backoff keeps a device that is really offline from triggering a scan
# on every poll; a successful poll resets it.
REDISCOVERY_BACKOFF = (60.0, 300.0, 900.0)

# Automatic UDP socket rebinding. A Marstek device can stop answering one
# (source IP, source port) session for hours while it answers every other
# source port, and ping keeps succeeding: the device is up, it just ignores
# that session. Nothing inside Home Assistant detects that, so the integration
# replaces its socket with one on a new port after the device has ignored a
# few polls in a row. The budget is deliberately small: the failure is a
# firmware bug, so repeated rebinds only hide it. Any successful poll resets
# the whole budget.
#
# 6 silent polls at the 30 s interval is ~3 minutes of silence: long enough to
# rule out a dropped datagram, short enough that a user notices the recovery
# instead of waiting for a restart.
REBIND_AFTER_SILENT_POLLS = 6
# Three attempts per episode, at most six in any 24 hours.
REBIND_MAX_ATTEMPTS = 3
REBIND_DAILY_LIMIT = 6
REBIND_DAILY_WINDOW = timedelta(hours=24)
# Wait this long after the first and second failed attempt before the next one.
REBIND_RETRY_DELAYS = (timedelta(minutes=30), timedelta(hours=2))
# After the third failed attempt: stop rebinding, slow the polling down and ask
# the user to power-cycle the device.
REBIND_COOLDOWN = timedelta(hours=6)
REBIND_BACKOFF_INTERVAL = timedelta(minutes=5)
# One request, matching the timeout every other single request uses. Rebinding
# must not run the whole five-method status round just to see if it worked.
# It is repeated because a single UDP datagram is regularly lost (the field
# report measured 10-33 % loss), and letting one dropped probe decide the next
# 30-minute backoff would turn a healthy device into a long outage.
REBIND_PROBE_TIMEOUT = 5.0
REBIND_PROBE_ATTEMPTS = 3
REBIND_PING_TIMEOUT = 2.0

# What the user should try once the silent device has a layer attributed to
# it. A protocol drop is explicitly NOT an offline device, so the advice must
# not send the user to the power switch.
_CONNECTION_HINTS: Final[dict[str, str]] = {
    "device_offline": (
        "The device is not reachable at all. Power it on and check that it is "
        "connected to Wi-Fi."
    ),
    "ha_network": (
        "No UDP reply reached Home Assistant. Check both the host network "
        "path and that the device's local API is still enabled."
    ),
    "protocol": (
        "Replies are arriving but are dropped before they can be matched, so "
        "the fault is in the request/reply protocol rather than an offline "
        "device."
    ),
    "device_silent": (
        "The device answers ping but ignores this UDP session. Reload the "
        "integration to open a new socket before treating it as offline."
    ),
    "unknown": (
        "The available checks could not settle the cause. Reload the "
        "integration to open a new UDP socket, then download diagnostics if "
        "the device stays silent."
    ),
}

# Repairs issues, one of each per config entry. The issue registry keys issues
# by (domain, issue_id), so the entry id keeps two devices from sharing -- and
# clearing -- one another's issue. Both are persistent: a restart keeps them
# visible until the device answers again, even though the in-memory per-episode
# flags are gone by then.
ISSUE_CONNECTION_LOST: Final = "connection_lost"
ISSUE_REBIND_EXHAUSTED: Final = "rebind_exhausted"


def entry_issue_id(entry_id: str, kind: str) -> str:
    """Return the Repairs issue id of one config entry for one issue kind."""
    return f"{kind}_{entry_id}"


class ConnectionRecovery:
    """Address rediscovery, rebind budget and outage diagnosis of one device."""

    def __init__(
        self,
        hass: HomeAssistant,
        session: DeviceSession,
        config_entry: ConfigEntry,
        *,
        set_update_interval: Callable[[timedelta], None],
        get_update_interval: Callable[[], timedelta | None],
    ) -> None:
        """Track one device's recovery budget and outage verdict."""
        self._hass = hass
        self._session = session
        self._entry = config_entry
        # The poll interval changes while a cooldown is active, so the module
        # asks the coordinator rather than keeping a second copy of it.
        self._set_update_interval = set_update_interval
        self._get_update_interval = get_update_interval
        # Automatic rebind budget for this device. Nothing here is persisted:
        # a restart starts a fresh budget, which is correct because a restart
        # also creates a new socket and therefore a new session.
        self._rebind_attempts = 0
        self._rebind_total = 0
        self._rebind_times: list[datetime] = []
        self._next_rebind_at: datetime | None = None
        self._rebind_cooldown_until: datetime | None = None
        self._last_rebind_at: datetime | None = None
        self._last_rebind_reason: str | None = None
        # Address recovery budget: see async_rediscover_address.
        self._rediscover_attempts = 0
        self._next_rediscover_at: float | None = None
        # Conclusion of the last outage check: which layer stopped answering
        # and the counters that say so. None while the device answers; also
        # what diagnostics exposes so a report can name the layer.
        self.health: dict[str, Any] | None = None
        # Reply counters as of the last successful poll, so an outage check
        # measures the silent episode rather than the client's lifetime.
        self._stats_baseline: dict[str, int] = {}
        # Repairs issue ids are derived from the entry id, so a reload or a
        # restart addresses the same issue this device created before. The
        # flags only remember that this episode already raised it: the issue
        # itself outlives the process, so deletion never depends on them.
        self._connection_issue_id = entry_issue_id(
            config_entry.entry_id, ISSUE_CONNECTION_LOST
        )
        self._rebind_issue_id = entry_issue_id(
            config_entry.entry_id, ISSUE_REBIND_EXHAUSTED
        )
        self._connection_issue_raised = False
        self._rebind_issue_raised = False

    @property
    def rebind_attempts(self) -> int:
        """Return how many rebinds this silent episode has spent."""
        return self._rebind_attempts

    @property
    def rebind_total(self) -> int:
        """Return how many automatic rebinds this device has triggered."""
        return self._rebind_total

    @property
    def last_rebind_at(self) -> datetime | None:
        """Return when the automatic rebind last ran, if it ever did."""
        return self._last_rebind_at

    @property
    def last_rebind_reason(self) -> str | None:
        """Return why the automatic rebind last ran."""
        return self._last_rebind_reason

    @property
    def next_rebind_at(self) -> datetime | None:
        """Return when the next automatic rebind is due, if one is pending."""
        return self._next_rebind_at

    @property
    def rebind_cooldown_until(self) -> datetime | None:
        """Return when automatic rebinding is allowed again after a pause."""
        return self._rebind_cooldown_until

    async def async_rediscover_address(self) -> str | None:
        """Broadcast once and return the address the device answers from now.

        Only runs when the cached address went silent: the device may have
        moved (Ethernet/Wi-Fi switch, new DHCP lease) while its hardware id
        stayed the same. Rate-limited because a device that is really offline
        answers nothing and must not trigger a broadcast on every poll.
        """
        if not self._entry.unique_id:
            return None
        now = monotonic()
        if self._next_rediscover_at is not None and now < self._next_rediscover_at:
            return None

        discovered = await async_find_device_ip(
            self._session.client,
            self._entry.unique_id,
            timeout=FAST_DISCOVERY_TIMEOUT,
        )
        if discovered is None or discovered == self._session.device_ip:
            delay = REDISCOVERY_BACKOFF[
                min(self._rediscover_attempts, len(REDISCOVERY_BACKOFF) - 1)
            ]
            self._next_rediscover_at = now + delay
            self._rediscover_attempts += 1
            return discovered
        self._rediscover_attempts = 0
        self._next_rediscover_at = None
        return discovered

    def reset_rediscovery(self) -> None:
        """Drop the discovery backoff after the device answered again."""
        self._rediscover_attempts = 0
        self._next_rediscover_at = None

    def apply_discovered_address(self, new_ip: str) -> None:
        """Persist a recovered address so reloads and restarts use it too."""
        if new_ip == self._session.device_ip:
            return
        old_ip = self._session.device_ip
        title = self._entry.title
        if old_ip and old_ip in title:
            title = title.replace(old_ip, new_ip)
        self._session.device_ip = new_ip
        self._hass.config_entries.async_update_entry(
            self._entry,
            data={**self._entry.data, CONF_HOST: new_ip},
            title=title,
        )
        _LOGGER.warning(
            "Device %s now answers at %s; updating the config entry",
            old_ip,
            new_ip,
        )

    async def async_try_address_recovery(self) -> bool:
        """Recover a moved device during polling.

        Returns True when the entry was updated; the caller then leaves the
        poll with the previous reading and the scheduled reload points every
        component at the new address.
        """
        discovered = await self.async_rediscover_address()
        if not discovered or discovered == self._session.device_ip:
            return False
        self.apply_discovered_address(discovered)
        self._hass.config_entries.async_schedule_reload(self._entry.entry_id)
        return True

    async def async_maybe_rebind(self, silent_polls: int) -> bool:
        """Replace the UDP socket when the device has ignored this session.

        Returns True when a rebind ran and the device answered the single
        probe request, which means the caller can treat the failed poll as
        recovered. The policy and its numbers are documented on the
        ``REBIND_*`` constants.
        """
        manager = self._session.manager
        if manager is None or silent_polls < REBIND_AFTER_SILENT_POLLS:
            return False

        now = dt_util.utcnow()
        if self._rebind_cooldown_until is not None:
            if now < self._rebind_cooldown_until:
                return False
            # The pause is over: allow a fresh episode, within the daily cap.
            self._rebind_cooldown_until = None
            self._rebind_attempts = 0
            self._next_rebind_at = None

        if self._next_rebind_at is not None and now < self._next_rebind_at:
            return False

        self._rebind_times = [
            stamp for stamp in self._rebind_times if now - stamp < REBIND_DAILY_WINDOW
        ]
        if len(self._rebind_times) >= REBIND_DAILY_LIMIT:
            self._enter_rebind_cooldown(
                f"{REBIND_DAILY_LIMIT} automatic rebinds within 24 hours"
            )
            return False

        # A device that does not answer ping is off or rebooting: a new source
        # port cannot help, and rebinding it would only churn sockets.
        if (
            await async_ping_host(
                self._session.device_ip, timeout=REBIND_PING_TIMEOUT
            )
            is False
        ):
            _LOGGER.warning(
                "Device %s does not answer ping; not rebinding the UDP socket "
                "(%d silent polls)",
                self._session.device_ip,
                silent_polls,
            )
            return False

        reason = f"no response for {silent_polls} consecutive polls"
        self._rebind_attempts += 1
        self._rebind_total += 1
        self._rebind_times.append(now)
        self._last_rebind_at = now
        self._last_rebind_reason = reason
        if not await manager.async_rebind(f"{self._session.device_ip}: {reason}"):
            self._schedule_next_rebind(now)
            return False

        if await self._async_probe_device():
            _LOGGER.warning(
                "Device %s answered again after the rebind (source port %s)",
                self._session.device_ip,
                self._session.source_port,
            )
            self.note_recovery(confirmed=False)
            return True

        self._schedule_next_rebind(now)
        return False

    async def _async_probe_device(self) -> bool:
        """Probe the new socket until it answers or the attempts are spent.

        A single GetDevice request, not the five-method status round: the point
        is to learn whether the device answers the new source port at all.
        The request is repeated because a single dropped datagram would
        otherwise schedule the next rebind 30 minutes out even though the new
        socket works.
        """
        for attempt in range(1, REBIND_PROBE_ATTEMPTS + 1):
            try:
                async with self._session.locked():
                    await self._session.request(
                        self._session.client.get_device_info,
                        self._session.device_ip,
                        port=self._session.device_port,
                        timeout=REBIND_PROBE_TIMEOUT,
                    )
            except (TimeoutError, OSError, TypeError) as err:
                _LOGGER.log(
                    logging.WARNING
                    if attempt == REBIND_PROBE_ATTEMPTS
                    else logging.INFO,
                    "Device %s still silent after the UDP rebind "
                    "(attempt %d/%d, %s: %s)",
                    self._session.device_ip,
                    attempt,
                    REBIND_PROBE_ATTEMPTS,
                    type(err).__name__,
                    err,
                )
                continue
            return True
        return False

    def _schedule_next_rebind(self, now: datetime) -> None:
        """Plan the next attempt, or pause rebinding after the last one."""
        if self._rebind_attempts >= REBIND_MAX_ATTEMPTS:
            self._enter_rebind_cooldown(
                f"{self._rebind_attempts} rebinds without an answer"
            )
            return
        delay = REBIND_RETRY_DELAYS[self._rebind_attempts - 1]
        self._next_rebind_at = now + delay
        _LOGGER.warning(
            "Next automatic rebind for %s in %d minutes (attempt %d/%d failed)",
            self._session.device_ip,
            int(delay.total_seconds() // 60),
            self._rebind_attempts,
            REBIND_MAX_ATTEMPTS,
        )

    def _enter_rebind_cooldown(self, reason: str) -> None:
        """Stop rebinding for a while and slow polling down.

        The device stopped answering even a brand-new source port, so the
        integration cannot recover it on its own; polling continues at a slow
        rate so the entity recovers by itself once the device is power-cycled.
        """
        self._rebind_cooldown_until = dt_util.utcnow() + REBIND_COOLDOWN
        self._next_rebind_at = None
        self._set_update_interval(REBIND_BACKOFF_INTERVAL)
        _LOGGER.error(
            "Device %s ignores new UDP source ports (%s); pausing automatic "
            "rebinding until %s and polling every %d minutes",
            self._session.device_ip,
            reason,
            self._rebind_cooldown_until.isoformat(timespec="seconds"),
            int(REBIND_BACKOFF_INTERVAL.total_seconds() // 60),
        )
        self.raise_rebind_issue(reason)

    def reply_stats(self) -> dict[str, Any] | None:
        """Return the UDP client's reply counters for this device.

        Returns None when the installed library predates ``get_stats`` or
        reports something other than counters, so the health check can still
        run on an older dependency.
        """
        getter = getattr(self._session.client, "get_stats", None)
        if not callable(getter):
            return None
        try:
            stats = getter(self._session.device_ip)
        except Exception:  # noqa: BLE001 - diagnostics must never break a poll
            return None
        counters = ("received", "matched", "unmatched", "id_mismatch")
        if not isinstance(stats, dict) or not all(
            isinstance(stats.get(key), int) for key in counters
        ):
            return None
        return stats

    def reset_reply_stats(self) -> None:
        """Forget the counters of the previous client after a rebind."""
        self._stats_baseline = {}

    def snapshot_reply_stats(self) -> None:
        """Remember the counters a successful poll ended on."""
        stats = self.reply_stats()
        if stats is None:
            self._stats_baseline = {}
            return
        self._stats_baseline = {
            key: stats[key]
            for key in ("received", "matched", "unmatched", "id_mismatch")
        }

    def _episode_reply_stats(self) -> dict[str, Any] | None:
        """Return how many replies arrived since the last successful poll."""
        stats = self.reply_stats()
        if stats is None:
            return None
        # A rebound client starts its counters at zero; clamp rather than
        # report a negative delta if the baseline was not cleared in time.
        episode = {
            key: max(0, stats[key] - self._stats_baseline.get(key, 0))
            for key in ("received", "matched", "unmatched", "id_mismatch")
        }
        episode["last_sent_id"] = stats.get("last_sent_id")
        episode["last_echoed_id"] = stats.get("last_echoed_id")
        return episode

    async def async_diagnose(self, silent_polls: int) -> dict[str, Any]:
        """Attribute one silent episode to a layer using three signals.

        ICMP reachability, whether any UDP packet arrived during the episode,
        and whether such packets were dropped as unmatched separate a device
        that is off from a broken host path and from a protocol mismatch.
        """
        stats = self._episode_reply_stats()
        ping = await async_ping_host(self._session.device_ip)
        # The verdict is stored in diagnostics, where the device IP is
        # redacted, so the summaries name the layer without repeating it.
        if ping is False:
            layer = "device_offline"
            summary = (
                "The device does not answer ICMP either, so it is off or off "
                "the network."
            )
        elif stats is not None and stats["unmatched"] > 0:
            layer = "protocol"
            if stats["id_mismatch"] > 0:
                summary = (
                    "Replies arrive but are dropped before matching: the "
                    f"firmware echoed request id {stats['last_sent_id']} as "
                    f"{stats['last_echoed_id']} (low 16 bits only)."
                )
            else:
                summary = (
                    f"{stats['unmatched']} replies arrived but none matched a "
                    "request, so the fault is in the reply handling rather "
                    "than an offline device."
                )
        elif stats is not None and stats["received"] == 0:
            layer = "ha_network"
            summary = (
                "No UDP reply reached Home Assistant during this outage "
                "although the device answers ICMP, so either the host path "
                "or the device's own UDP service is at fault."
            )
        elif stats is not None:
            layer = "device_silent"
            summary = (
                "The device answers ICMP and sent packets, but none of them "
                "answered a request on this UDP session."
            )
        elif ping is True:
            # Without the reply counters an unmatched reply is possible too,
            # so naming a layer here would be a guess. Keep the verdict open.
            layer = "unknown"
            summary = (
                "The device answers ICMP, but the installed library cannot "
                "report reply counters, so a silent device, a protocol "
                "mismatch and a host path fault cannot be told apart."
            )
        else:
            layer = "unknown"
            summary = (
                "The ICMP check was unavailable and the installed library "
                "cannot report reply counters."
            )
        return {
            "checked_at": dt_util.utcnow().isoformat(timespec="seconds"),
            "layer": layer,
            "summary": summary,
            "silent_polls": silent_polls,
            "ping": ping,
            "episode_replies": stats,
        }

    def raise_connection_issue(self, health: dict[str, Any]) -> None:
        """Report the lost device in Repairs, once per outage.

        Repairs carries the whole diagnosis in the issue description, keeps the
        entry across restarts and removes it as soon as the device answers, so
        it replaces the persistent notification the integration used to raise.
        """
        if self._connection_issue_raised or self._rebind_issue_raised:
            # The power-cycle issue already names this outage and the action
            # that ends it; a second entry would only repeat the diagnosis.
            return
        self._connection_issue_raised = True
        layer = str(health["layer"])
        stats = health.get("episode_replies")
        replies = (
            ", ".join(f"{key}={stats[key]}" for key in sorted(stats))
            if isinstance(stats, dict)
            else "not reported by the installed library"
        )
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            self._connection_issue_id,
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_CONNECTION_LOST,
            translation_placeholders={
                "host": self._session.device_ip,
                "layer": layer,
                "silent_polls": str(health["silent_polls"]),
                "checked_at": str(health["checked_at"]),
                "summary": str(health["summary"]),
                "hint": _CONNECTION_HINTS.get(layer, ""),
                "replies": replies,
            },
            data={
                "host": self._session.device_ip,
                "layer": layer,
                "silent_polls": int(health["silent_polls"]),
                "checked_at": str(health["checked_at"]),
            },
        )

    def _withdraw_connection_issue(self) -> None:
        """Delete the connection issue but keep its diagnosis for diagnostics."""
        self._connection_issue_raised = False
        ir.async_delete_issue(self._hass, DOMAIN, self._connection_issue_id)

    def clear_health(self) -> None:
        """Forget the outage verdict once the device answers again."""
        self.health = None
        self._withdraw_connection_issue()

    def raise_rebind_issue(self, reason: str) -> None:
        """Ask the user to power-cycle the device, once per cooldown.

        Withdraws the connection issue first: this entry describes the same
        outage and adds the action that clears it, so showing both would only
        give conflicting advice.
        """
        if self._rebind_issue_raised:
            return
        self._rebind_issue_raised = True
        self._withdraw_connection_issue()
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            self._rebind_issue_id,
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_REBIND_EXHAUSTED,
            translation_placeholders={
                "host": self._session.device_ip,
                "reason": reason,
                "cooldown_hours": str(int(REBIND_COOLDOWN.total_seconds() // 3600)),
                "poll_minutes": str(int(REBIND_BACKOFF_INTERVAL.total_seconds() // 60)),
            },
            data={
                "host": self._session.device_ip,
                "rebind_attempts": self._rebind_attempts,
                "rebind_total": self._rebind_total,
                "last_rebind_at": self._last_rebind_at.isoformat(timespec="seconds")
                if self._last_rebind_at is not None
                else None,
            },
        )

    @callback
    def clear_issues(self) -> None:
        """Withdraw both Repairs issues, e.g. when the entry unloads.

        A removed integration must not leave a repair behind that nothing can
        clear any more.
        """
        self.health = None
        self._withdraw_connection_issue()
        self._rebind_issue_raised = False
        ir.async_delete_issue(self._hass, DOMAIN, self._rebind_issue_id)

    def note_recovery(self, *, confirmed: bool) -> None:
        """Clear the rebind budget after the device answered again.

        ``confirmed`` is True when a full poll answered: then even the guard
        window is dropped. A probe answers with a single request, so the next
        scheduled poll still has to confirm it; keeping a guard window stops a
        device that answers a probe but not a full round from rebinding every
        30 seconds.
        """
        paused = self._rebind_cooldown_until is not None
        self._rebind_attempts = 0
        self._rebind_times.clear()
        self._rebind_cooldown_until = None
        self._next_rebind_at = (
            None if confirmed else dt_util.utcnow() + REBIND_RETRY_DELAYS[0]
        )
        if self._get_update_interval() != SCAN_INTERVAL:
            self._set_update_interval(SCAN_INTERVAL)
        if paused:
            _LOGGER.warning(
                "Device %s answered again; automatic UDP rebinding re-enabled",
                self._session.device_ip,
            )
        # Not gated on ``_rebind_issue_raised``: a persistent issue raised
        # before a restart must still disappear on the first good poll.
        self._rebind_issue_raised = False
        ir.async_delete_issue(self._hass, DOMAIN, self._rebind_issue_id)
        self.clear_health()
