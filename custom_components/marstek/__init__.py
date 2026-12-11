"""The Marstek integration."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import logging
from collections.abc import Callable, Coroutine
from functools import partial
from pathlib import Path
from typing import Any

import voluptuous as vol
from aiomarstek import (
    MarstekManualSlot,
    MarstekSetError,
    MarstekUDPClient,
    normalize_ip_address,
)
from homeassistant.components.frontend import async_remove_panel
from homeassistant.components.http.server import StaticPathConfig
from homeassistant.components.panel_custom import (
    async_register_panel as async_register_custom_panel,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.target import (
    SelectedEntities,
    TargetSelection,
    async_extract_referenced_entity_ids,
)
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_TIME_SYNC,
    DOMAIN,
    ECHARTS_JS_URL,
    LITEPICKER_CSS_URL,
    LITEPICKER_JS_URL,
    MARSTEK_IMG_URL,
    MARSTEK_LOGO_URL,
    PANEL_COMPONENT_NAME,
    PANEL_ICON,
    PANEL_JS_URL,
    PANEL_SRC_URL,
    PANEL_STYLES_URL,
    PANEL_TITLE,
    PANEL_URL_PATH,
    STATIC_URL_PATH,
    TIME_SYNC_OFF,
    power_version_options,
)
from .coordinator import (
    MARSTEK_UDP_CLIENT,
    MARSTEK_UDP_MANAGER,
    MarstekConfigEntry,
    MarstekDataUpdateCoordinator,
)
from .helpers import MarstekUDPClientManager, async_create_udp_client
from .service_auth import async_check_control_permissions
from .service_schema import (
    ATTR_MODE,
    ATTR_POWER_VERSION,
    ATTR_VALUE,
    DEFAULT_CHARGE_POWER_MAX,
    DEFAULT_DISCHARGE_POWER_MAX,
    SET_DOD_FIELDS,
    SET_MANUAL_SCHEDULE_FIELDS,
    SET_MODE_FIELDS,
    SET_POWER_VERSION_FIELDS,
    SET_TIME_SYNC_MODE_FIELDS,
    build_manual_slots,
    build_mode_config,
    is_tombstone,
    slot_key,
    tombstone_for,
)
from .telegram import (
    async_setup_telegram,
    async_track_entry,
    async_untrack_entry,
)

_LOGGER = logging.getLogger(__name__)

# Last bundle hash registered in hass.data, so a reload can tell whether the
# front-end files moved.
PANEL_STAMP_KEY = f"{DOMAIN}_panel_stamp"

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# A queued device command, and a factory that builds one for a given device.
# The factory returns None when the device needs no command at all -- a
# schedule whose rows are already stored -- so the target is skipped instead
# of writing a no-op.
TargetAction = Callable[[], Coroutine[Any, Any, None]]
TargetActionFactory = Callable[[MarstekDataUpdateCoordinator], TargetAction | None]
# Optional pre-flight check run against every target before anything is queued.
TargetValidator = Callable[[MarstekDataUpdateCoordinator], None]

# Wrap each business-field set with the entity-service target keys so the
# target selector's entity_id/area_id/device_id survive schema validation.
SET_MODE_SERVICE_SCHEMA = cv.make_entity_service_schema(SET_MODE_FIELDS)
SET_DOD_SERVICE_SCHEMA = cv.make_entity_service_schema(SET_DOD_FIELDS)
SET_MANUAL_SCHEDULE_SERVICE_SCHEMA = cv.make_entity_service_schema(
    SET_MANUAL_SCHEDULE_FIELDS
)
SET_POWER_VERSION_SERVICE_SCHEMA = cv.make_entity_service_schema(
    SET_POWER_VERSION_FIELDS
)
SET_TIME_SYNC_MODE_SERVICE_SCHEMA = cv.make_entity_service_schema(
    SET_TIME_SYNC_MODE_FIELDS
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Marstek integration.

    The shared UDP client is created once and lives for the lifetime of
    the integration; a coordinator may replace it later with a socket on a new
    local port when a device stops answering the current one (see
    ``MarstekUDPClientManager``). If creation fails, integration setup fails
    and the config entries stay not loaded; reloading the integration retries.
    """
    try:
        udp_client = await async_create_udp_client(hass)
    except OSError as err:
        if err.errno == errno.EADDRINUSE:
            raise HomeAssistantError(
                "Marstek could not open a local UDP socket because the port "
                "is already in use. Stop the other process using that UDP "
                "port and try again."
            ) from err
        raise
    hass.data[MARSTEK_UDP_CLIENT] = udp_client

    def _publish_client(client: MarstekUDPClient) -> None:
        """Keep the client the config flow reads in sync after a rebind."""
        hass.data[MARSTEK_UDP_CLIENT] = client

    udp_manager = MarstekUDPClientManager(hass, udp_client, publish=_publish_client)
    hass.data[MARSTEK_UDP_MANAGER] = udp_manager

    async def close_udp_client(_: Event) -> None:
        """Clean up the shared UDP client when Home Assistant stops."""
        await udp_manager.async_shutdown()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, close_udp_client)

    _async_setup_services(hass)

    await _async_setup_panel(hass)

    # Telegram notifications are optional; a broken settings file must not take
    # the whole integration (and its panel) down with it.
    try:
        await async_setup_telegram(hass)
    except Exception:
        _LOGGER.exception("Could not start the Telegram notifications")

    return True


def _frontend_stamp(static_dir: Path) -> str:
    """Return a short content hash for the whole browser bundle.

    Every served file contributes, so touching a stylesheet or a module moves the
    panel URL's cache-buster just like a panel.js edit does. Falls back to "0"
    when the directory cannot be read, which keeps panel registration alive.
    """
    digest = hashlib.sha1(usedforsecurity=False)
    try:
        files = sorted(p for p in static_dir.rglob("*") if p.is_file())
    except OSError:
        return "0"
    for path in files:
        if "__pycache__" in path.parts:
            continue
        digest.update(path.relative_to(static_dir).as_posix().encode())
        try:
            digest.update(path.read_bytes())
        except OSError:
            continue
    return digest.hexdigest()[:10]


async def _async_setup_panel(
    hass: HomeAssistant, *, only_if_changed: bool = False
) -> None:
    """Register the Marstek sidebar panel and its static resources.

    The panel is a vanilla custom element (frontend/panel.js) backed by a local
    ECharts bundle for the statistics charts. ``panel_custom``'s register
    helper has no update flag, so any prior panel is removed first to keep
    registration idempotent across integration reloads; static paths are
    best-effort because a previous load may already serve them.

    ``only_if_changed`` makes the call cheap and harmless: it recomputes the
    bundle hash and does nothing unless the files moved on disk. Configuration
    entry reloads pass it so a front-end edit is picked up without restarting
    Home Assistant -- the new hash means a new module URL, which is what makes
    the browser fetch the new ES modules.
    """
    # Browser assets are grouped in frontend/; brand/ stays at the component
    # root because HACS reads it from there.
    component_dir = Path(__file__).parent
    static_dir = component_dir / "frontend"

    # Content hash of the whole bundle. It is used twice: as a path segment (see
    # below) and, indirectly, by the panel's stylesheet fetches. Hashing reads
    # every served file, so it runs off the event loop.
    panel_stamp = await hass.async_add_executor_job(_frontend_stamp, static_dir)
    if only_if_changed and hass.data.get(PANEL_STAMP_KEY) == panel_stamp:
        # Nothing changed on disk: the existing panel URL still points at the
        # same bytes, so skip the route/panel churn entirely.
        return
    hass.data[PANEL_STAMP_KEY] = panel_stamp
    # A content-addressed prefix for the bundle. ES modules import each other
    # with plain relative paths, so the only way to version them all at once is
    # to move the directory they resolve against: with the panel loaded from
    # /marstek_static/<hash>/panel.js, "./src/views.js" resolves inside the same
    # hashed tree. Without this, the browser can pair a fresh views.js with a
    # cached util.js (they have no query string of their own) and the panel dies
    # with "does not provide an export named ...".
    asset_base = f"{STATIC_URL_PATH}/{panel_stamp}"

    # Register one path at a time: the router rejects a route that is already
    # registered (aiohttp raises RuntimeError) and a single batched call aborts
    # at the first conflict, which would silently skip every route listed after
    # panel.js on the second load of the integration.
    static_paths = (
        # The whole bundle under the hashed prefix: modules, styles, images and
        # the vendored chart/picker bundles.
        StaticPathConfig(asset_base, str(static_dir), False),
        # Unhashed routes are kept for the deploy script's verification and for
        # anything still holding an older URL.
        StaticPathConfig(PANEL_JS_URL, str(static_dir / "panel.js"), False),
        StaticPathConfig(ECHARTS_JS_URL, str(static_dir / "echarts.min.js"), False),
        StaticPathConfig(LITEPICKER_JS_URL, str(static_dir / "litepicker.js"), False),
        StaticPathConfig(LITEPICKER_CSS_URL, str(static_dir / "litepicker.css"), False),
        # Modular frontend: ES modules and stylesheets are served as whole
        # directories so adding a module or a stylesheet needs no Python change.
        StaticPathConfig(PANEL_SRC_URL, str(static_dir / "src"), False),
        StaticPathConfig(PANEL_STYLES_URL, str(static_dir / "styles"), False),
        # The navbar wordmark is served straight from brand/, so the panel and
        # HACS share one copy of the asset.
        StaticPathConfig(
            MARSTEK_LOGO_URL, str(component_dir / "brand" / "logo@2x.png"), False
        ),
        StaticPathConfig(MARSTEK_IMG_URL, str(static_dir / "img"), False),
    )
    for config in static_paths:
        try:
            await hass.http.async_register_static_paths([config])
        except (ValueError, RuntimeError) as err:
            # Already served by a previous load of this integration.
            _LOGGER.debug(
                "Marstek static path %s already registered: %s",
                config.url_path,
                err,
            )

    # Re-register cleanly: remove any prior panel (ignore if absent) then add.
    with contextlib.suppress(ValueError):
        async_remove_panel(hass, PANEL_URL_PATH, warn_if_unknown=False)

    await async_register_custom_panel(
        hass,
        frontend_url_path=PANEL_URL_PATH,
        webcomponent_name=PANEL_COMPONENT_NAME,
        module_url=f"{asset_base}/panel.js",
        sidebar_title=PANEL_TITLE,
        sidebar_icon=PANEL_ICON,
        require_admin=False,
        config_panel_domain=DOMAIN,
    )


@callback
def _async_setup_services(hass: HomeAssistant) -> None:
    """Register the Marstek configuration services."""
    if hass.services.has_service(DOMAIN, "set_mode"):
        return

    async def set_mode(call: ServiceCall) -> None:
        """Switch device(s) to a new operating mode."""
        try:
            config = build_mode_config(call.data)
        except vol.Invalid as err:
            raise ServiceValidationError(
                f"Invalid mode configuration: {err.msg}"
            ) from err
        # Mode switches (auto/manual/ups) share the "device_mode" key so they
        # coalesce to the latest request; the control shows the mode the device
        # acknowledged.
        expect = config.mode
        await _async_apply_to_targets(
            hass,
            call,
            "device_mode",
            _bind("set_device_mode", config),
            expect=expect,
        )

    async def set_dod(call: ServiceCall) -> None:
        """Set the discharge depth."""
        value = int(call.data[ATTR_VALUE])
        await _async_apply_to_targets(
            hass,
            call,
            "dod",
            _bind("set_dod", value),
            expect=float(value),
        )

    async def set_manual_schedule(call: ServiceCall) -> None:
        """Replace the Manual-mode time schedule of the targeted device(s).

        The call carries the whole table, but each device is only sent what it
        does not already hold: rows whose slot (identified by ``time_num``) is
        missing from the known schedule or differs from it. A row the table no
        longer has is deleted by writing an empty, disabled slot over it,
        because ES.SetMode has no delete command and omitting the slot would
        leave it running. Each slot is still its own single-object
        ``manual_cfg``.

        The baseline is the coordinator's view of the schedule (see
        ``_schedule_baseline``); without one the whole table is written and
        nothing is deleted.

        The schema checks types and per-field ranges; the per-target check
        below caps each *written* slot by the setting the device reports for
        its sign: Maximum Charge Power for a charge slot, Maximum Grid Power
        for a discharge slot. Tombstones are exempt -- they keep the power the
        device already accepted for that slot, and a disabled slot cannot run.
        """
        try:
            slots = build_manual_slots(call.data)
        except vol.Invalid as err:
            raise ServiceValidationError(f"Invalid manual schedule: {err.msg}") from err

        def planned(
            coordinator: MarstekDataUpdateCoordinator,
        ) -> tuple[MarstekManualSlot, ...]:
            return _manual_slots_to_write(coordinator, slots)

        def check_supported(coordinator: MarstekDataUpdateCoordinator) -> None:
            if not hasattr(coordinator.udp_client, "set_manual_schedule"):
                raise ServiceValidationError(
                    "The installed aiomarstek does not support writing a "
                    "Manual schedule; update the library"
                )
            data = coordinator.data
            charge_max = (
                getattr(data, "max_charge_power", None) or DEFAULT_CHARGE_POWER_MAX
            )
            discharge_max = (
                getattr(data, "power_version", None) or DEFAULT_DISCHARGE_POWER_MAX
            )
            for slot in planned(coordinator):
                if is_tombstone(slot):
                    continue
                if slot.power < 0:
                    limit, setting = int(charge_max), "Maximum Charge Power"
                else:
                    limit, setting = int(discharge_max), "Maximum Grid Power"
                if abs(slot.power) > limit:
                    raise ServiceValidationError(
                        f"Slot {slot.time_num} asks for {abs(slot.power)} W, but "
                        f"the device's {setting} is {limit} W"
                    )

        def action_for(
            coordinator: MarstekDataUpdateCoordinator,
        ) -> TargetAction | None:
            to_write = planned(coordinator)
            if not to_write:
                _LOGGER.debug(
                    "Manual schedule of %s is already stored; nothing to write",
                    coordinator.device_ip,
                )
                return None
            written = sum(1 for slot in to_write if not is_tombstone(slot))
            _LOGGER.debug(
                "Updating Manual schedule of %s: %d written, %d deleted",
                coordinator.device_ip,
                written,
                len(to_write) - written,
            )
            return partial(
                coordinator.udp_client.set_manual_schedule,
                coordinator.device_ip,
                to_write,
                port=coordinator.device_port,
            )

        await _async_apply_to_targets(
            hass,
            call,
            "manual_slots",
            action_for,
            validate=check_supported,
            expect=slots,
        )

    async def set_power_version(call: ServiceCall) -> None:
        """Set the charge/discharge power version.

        The schema accepts the global documented set; the per-model
        restriction is enforced here against each target device, because a
        service call may target devices of different models. All targets are
        validated before any command is sent, so a multi-device call never
        leaves some devices changed and others untouched.
        """
        version = int(call.data[ATTR_POWER_VERSION])

        def check_supported(coordinator: MarstekDataUpdateCoordinator) -> None:
            allowed = power_version_options(coordinator.device_info.device_type)
            if version not in allowed:
                raise ServiceValidationError(
                    f"Power version {version} W is not supported for "
                    f"{coordinator.device_info.device_type}; allowed: "
                    f"{', '.join(str(v) for v in allowed)}"
                )

        await _async_apply_to_targets(
            hass,
            call,
            "power_version",
            _bind("set_power_version", version),
            validate=check_supported,
            expect=str(version),
        )

    async def set_time_sync_mode(call: ServiceCall) -> None:
        """Choose when Home Assistant may correct the device clock.

        The choice is a config entry option, so it survives a restart, but it
        is written from the panel rather than from an options dialog. The
        coordinator rebuilds its clock timers in place, so the change does not
        tear down and recreate the entities.
        """
        mode = str(call.data[ATTR_MODE])
        for coordinator in await _async_resolve_coordinators(hass, call):
            await coordinator.async_set_time_sync_mode(mode)
            entry = coordinator.config_entry
            hass.config_entries.async_update_entry(
                entry, options={**entry.options, CONF_TIME_SYNC: mode}
            )

    async def reconnect(call: ServiceCall) -> None:
        """Replace the UDP socket so the device sees a new source port.

        The coordinator does this by itself when a device stops answering
        (see the ``REBIND_*`` constants), but a manual trigger is useful right
        after the device was power-cycled, or to retry immediately instead of
        waiting out the automatic pause. It is not bound by the automatic
        budget.
        """
        coordinators = await _async_resolve_coordinators(hass, call)
        manager = hass.data.get(MARSTEK_UDP_MANAGER)
        if manager is None:
            raise HomeAssistantError("The Marstek UDP client is not running")
        if not await manager.async_rebind("manual marstek.reconnect"):
            raise HomeAssistantError(
                "Could not open a new UDP socket for Marstek: "
                f"{manager.last_rebind_error or 'unknown error'}"
            )
        for coordinator in coordinators:
            coordinator.async_note_manual_reconnect()
            await coordinator.async_request_refresh()

    hass.services.async_register(DOMAIN, "set_mode", set_mode, SET_MODE_SERVICE_SCHEMA)
    hass.services.async_register(DOMAIN, "set_dod", set_dod, SET_DOD_SERVICE_SCHEMA)
    # ``reconnect`` replaces the socket shared by every device and
    # ``set_time_sync_mode`` rewrites a config entry option, so both are
    # configuration changes rather than entity control and stay admin-only.
    # Automations (calls without a user) are still trusted by the admin
    # handler.
    async_register_admin_service(
        hass,
        DOMAIN,
        "set_time_sync_mode",
        set_time_sync_mode,
        SET_TIME_SYNC_MODE_SERVICE_SCHEMA,
    )
    # The default admin-service schema accepts no extra keys, so pass a
    # target schema: reconnect is addressed by entity/device/area like the
    # other services.
    async_register_admin_service(
        hass,
        DOMAIN,
        "reconnect",
        reconnect,
        cv.make_entity_service_schema({}),
    )
    hass.services.async_register(
        DOMAIN,
        "set_manual_schedule",
        set_manual_schedule,
        SET_MANUAL_SCHEDULE_SERVICE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        "set_power_version",
        set_power_version,
        SET_POWER_VERSION_SERVICE_SCHEMA,
    )


def _async_selected_entities(
    hass: HomeAssistant, call: ServiceCall
) -> SelectedEntities:
    """Expand the service target into explicit and indirect entity ids.

    ``referenced`` holds the entity ids the caller named directly; device,
    area, floor and label targets land in ``indirectly_referenced``. The
    distinction matters: a directly named entity that is not a Marstek entity
    is a user error worth raising, while an area that also contains another
    integration's entities must not fail the whole call.
    """
    return async_extract_referenced_entity_ids(hass, TargetSelection(call.data), True)


async def _async_resolve_coordinators(
    hass: HomeAssistant, call: ServiceCall
) -> list[MarstekDataUpdateCoordinator]:
    """Resolve the deduplicated coordinators targeted by a service call.

    Services accept multiple entities, areas or device targets; each resolves
    to one or more entities, and each Marstek entity belongs to one device.
    Coordinators are deduplicated by device IP so a multi-target call acts on
    each device once. Only loaded Marstek entries are usable, so an entry that
    failed setup is reported (explicit target) or skipped (area expansion).
    """
    selected = _async_selected_entities(hass, call)
    explicit = selected.referenced
    candidates = set(explicit) | set(selected.indirectly_referenced)
    if not candidates:
        raise ServiceValidationError(
            "No Marstek entities were targeted by this service call; "
            "provide at least one entity_id, device_id, or area_id."
        )

    seen: set[str] = set()
    coordinators: list[MarstekDataUpdateCoordinator] = []
    matched: set[str] = set()
    for entity_id in sorted(candidates):
        coordinator = _coordinator_for_entity(
            hass, entity_id, strict=entity_id in explicit
        )
        if coordinator is None:
            continue
        matched.add(entity_id)
        if coordinator.device_ip in seen:
            continue
        seen.add(coordinator.device_ip)
        coordinators.append(coordinator)

    if not coordinators:
        raise ServiceValidationError(
            "No loaded Marstek device matched the service target."
        )
    # The caller must hold control rights on every matched Marstek entity
    # before any command leaves for the devices. The framework does not
    # enforce this for plain services (see service_auth), and the check
    # covers only entities this integration would act on, so a mixed area
    # keeps working for users who cannot control its neighbours.
    await async_check_control_permissions(hass, call, matched)
    return coordinators


def _bind(client_method: str, *args: object, **kwargs: object) -> TargetActionFactory:
    """Return a factory binding a UDP client method to one target device.

    Every device command has the ``client_method(device_ip, *args, port=...)``
    shape, so only the device (known per target) has to be filled in late; the
    method and its arguments are bound once with :func:`functools.partial`
    instead of nesting one lambda per target inside another.
    """

    def factory(coordinator: MarstekDataUpdateCoordinator) -> TargetAction:
        return partial(
            getattr(coordinator.udp_client, client_method),
            coordinator.device_ip,
            *args,
            port=coordinator.device_port,
            **kwargs,
        )

    return factory


def _schedule_baseline(
    coordinator: MarstekDataUpdateCoordinator,
) -> tuple[MarstekManualSlot, ...] | None:
    """Return the schedule this device is expected to hold, None if unknown.

    The coordinator's own view leads: the readback while the unit reports its
    slots, the persisted copy while it runs another mode, the schedule of a
    write the device has just acknowledged. That is also the table the panel
    was showing, so a diff against it writes exactly what the user changed.
    Deleted rows are excluded from that view already (the coordinator drops
    tombstones), which is what keeps an old deletion from being written twice.
    """
    return coordinator.manual_slots


def _manual_slots_to_write(
    coordinator: MarstekDataUpdateCoordinator,
    desired: tuple[MarstekManualSlot, ...],
) -> tuple[MarstekManualSlot, ...]:
    """Return the slots this device still needs, tombstones included.

    Unchanged rows are left alone: every slot is its own ES.SetMode, so a
    write the device did not need can restart the window the slot covers.
    Rows the panel removed travel the other way -- the firmware has no delete
    command, so each of them is overwritten with an empty, disabled slot.

    Without any known baseline the whole table is written and nothing is
    deleted: with no scheduled copy there is no way to tell a row the user
    removed from one this integration never saw.
    """
    baseline = _schedule_baseline(coordinator)
    if baseline is None:
        return desired

    current = {slot.time_num: slot for slot in baseline}
    wanted = {slot.time_num for slot in desired}
    tombstones = [
        tombstone_for(slot) for slot in baseline if slot.time_num not in wanted
    ]
    changed = [
        slot
        for slot in desired
        if (held := current.get(slot.time_num)) is None
        or slot_key(held) != slot_key(slot)
    ]
    # A deleted row stops running before the row replacing its window starts.
    return (*tombstones, *changed)


def _failure_reason(err: Exception) -> str:
    """Return the device's own reason for a failed write, when it has one."""
    reason = getattr(err, "reason", None)
    return str(reason) if reason is not None else str(err)


async def _async_apply_to_targets(
    hass: HomeAssistant,
    call: ServiceCall,
    key: str,
    action_factory: TargetActionFactory,
    validate: TargetValidator | None = None,
    expect: Any = None,
) -> None:
    """Queue a write on every Marstek device targeted by a service call.

    The write goes through the same per-device queue the entities use, so a
    service call and an entity click are ordered by arrival. Every target is
    attempted even when one fails, then the combined failure is surfaced so
    callers (automations, scripts, UI) see that the command did not take effect.

    ``validate`` runs against every resolved coordinator *before* anything is
    queued, so a call that is invalid for one target leaves all devices
    untouched (``set_power_version`` depends on the model's allowed values).

    ``expect`` is the value the controls should show once the device
    acknowledges the command, so a service call moves the UI exactly like an
    entity click does; the readback that follows corrects it either way.

    A factory may return ``None`` for a target that needs no command at all
    (a Manual schedule whose rows the device already holds); that target is
    skipped without a write and without a readback.
    """
    coordinators = await _async_resolve_coordinators(hass, call)
    if validate is not None:
        for coordinator in coordinators:
            validate(coordinator)

    failures: list[str] = []
    for coordinator in coordinators:
        action = action_factory(coordinator)
        if action is None:
            continue
        try:
            await coordinator.async_write(key, action, expect=expect)
        except (MarstekSetError, RuntimeError, OSError) as err:
            # A shut-down queue (RuntimeError) or an unreachable device (OSError,
            # TimeoutError) must not stop the remaining targets. Cancellation is
            # deliberately not caught: an aborted call stops the whole loop.
            _LOGGER.error(
                "Marstek command failed for %s: %s", coordinator.device_ip, err
            )
            failures.append(f"{coordinator.device_ip}: {_failure_reason(err)}")

    if failures:
        raise HomeAssistantError("Marstek command failed for: " + "; ".join(failures))


def _coordinator_for_entity(
    hass: HomeAssistant, entity_id: str, *, strict: bool
) -> MarstekDataUpdateCoordinator | None:
    """Return the coordinator owning a targeted entity, or skip it.

    ``strict`` is True for entities the caller named explicitly: those must be
    Marstek entities of a loaded entry, so a typo or a non-Marstek entity
    surfaces as an error. Entities expanded from a device/area/floor/label are
    filtered instead, so a mixed area still works.
    """
    ent_reg = er.async_get(hass)
    entity = ent_reg.async_get(entity_id)
    # ``platform`` is the integration that owns the entity ("marstek");
    # ``domain`` is the entity domain derived from the entity_id ("select",
    # "sensor", ...), so the integration check must use ``platform``.
    if entity is None or entity.platform != DOMAIN:
        _skip_target(strict, f"entity {entity_id} is not a Marstek entity")
        return None

    # config_entry_id is None for a registry entry that is not tied to a
    # config entry; async_get_entry expects a str, so check before calling.
    entry = (
        hass.config_entries.async_get_entry(entity.config_entry_id)
        if entity.config_entry_id
        else None
    )
    if entry is None or entry.domain != DOMAIN:
        _skip_target(
            strict, f"entity {entity_id} is not tied to a Marstek config entry"
        )
        return None
    if entry.state is not ConfigEntryState.LOADED:
        _skip_target(strict, f"the config entry for {entity_id} is not loaded")
        return None

    # runtime_data only exists once async_setup_entry stored a coordinator, and
    # HA deletes it again on unload, so it must never be read unguarded.
    coordinator: MarstekDataUpdateCoordinator | None = getattr(
        entry, "runtime_data", None
    )
    if coordinator is None:
        _skip_target(strict, f"the config entry for {entity_id} has no runtime data")
        return None
    return coordinator


def _skip_target(strict: bool, reason: str) -> None:
    """Raise for an explicitly named target, ignore an expanded one."""
    if strict:
        raise ServiceValidationError(f"Cannot use this target: {reason}")
    _LOGGER.debug("Skipping service target: %s", reason)


async def _async_options_updated(
    hass: HomeAssistant, entry: MarstekConfigEntry
) -> None:
    """Apply an options change without reloading the entry.

    The clock sync option only steers the coordinator's timers, and the
    coordinator can rebuild those in place, so a change (now written by the
    panel's service) must not tear down the entities for a reload. An entry
    without runtime data -- e.g. during setup -- still reloads.
    """
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is None:
        await hass.config_entries.async_reload(entry.entry_id)
        return
    await coordinator.async_set_time_sync_mode(
        str(entry.options.get(CONF_TIME_SYNC, TIME_SYNC_OFF))
    )


async def async_setup_entry(hass: HomeAssistant, entry: MarstekConfigEntry) -> bool:
    """Set up Marstek from a config entry."""
    # Entries created before the address was canonicalized can still hold a
    # zero-padded literal (192.168.03.60). Sending to that string fails on
    # musl and the reply source check compares strings, so the entry would
    # never connect until it was removed and re-added.
    stored_host = entry.data[CONF_HOST]
    normalized_host = normalize_ip_address(stored_host)
    if normalized_host != stored_host:
        _LOGGER.warning(
            "Normalizing the stored address of %s from %s to %s",
            entry.title,
            stored_host,
            normalized_host,
        )
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_HOST: normalized_host}
        )

    udp_manager: MarstekUDPClientManager | None = hass.data.get(MARSTEK_UDP_MANAGER)
    coordinator = MarstekDataUpdateCoordinator(
        hass,
        entry,
        hass.data[MARSTEK_UDP_CLIENT],
        udp_manager,
    )
    entry.runtime_data = coordinator
    # Follow the shared client when a rebind replaces it, so this device keeps
    # polling instead of sending into a closed socket.
    if udp_manager is not None:
        entry.async_on_unload(udp_manager.async_add_listener(coordinator.adopt_client))
    # The clock sync option is written by the panel's service and applied in
    # place by the listener; it never needs a reload of the running entry.
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await coordinator.async_config_entry_first_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Pick up front-end edits on a reload: this only does work when the bundle
    # hash moved, in which case the panel gets a new URL and the browser refetches
    # every module. A no-op during normal startup (async_setup already ran).
    await _async_setup_panel(hass, only_if_changed=True)

    try:
        await async_track_entry(hass, entry)
    except Exception:
        _LOGGER.exception(
            "Could not start Telegram alerts for entry %s", entry.entry_id
        )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: MarstekConfigEntry) -> bool:
    """Unload a config entry.

    Platforms are unloaded *before* the coordinator is shut down: a failed
    platform unload leaves the entities (and the entry) loaded, so the
    coordinator must keep polling and stay fully usable. Shutting down first
    would cancel the scheduled and debounced refresh, and no public API can
    restart them -- the entities would then stay loaded but frozen.
    """
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    # The Repairs issues this entry may have raised must not outlive it: the
    # registry keeps persistent issues across restarts, and nothing would clear
    # them once the coordinator is gone.
    entry.runtime_data.async_clear_issues()
    await entry.runtime_data.async_shutdown()

    try:
        await async_untrack_entry(hass, entry)
    except Exception:
        _LOGGER.exception("Could not stop Telegram alerts for entry %s", entry.entry_id)
    return True
