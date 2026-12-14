"""User permission checks for the Marstek services.

Home Assistant enforces entity rights inside the entity-service framework
and the API layers only; a plain ``hass.services.async_register`` handler
receives no enforcement at all, so a restricted account could otherwise
drive a device it is not allowed to touch through these services.
``call.context`` still carries the calling user, which is enough to apply
the same ``POLICY_CONTROL`` policy the rest of Home Assistant uses.
"""

from __future__ import annotations

from collections.abc import Iterable

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import Unauthorized, UnknownUser


async def async_check_control_permissions(
    hass: HomeAssistant, call: ServiceCall, entity_ids: Iterable[str]
) -> None:
    """Require control rights on every targeted entity.

    A call without a user context comes from Home Assistant itself (an
    automation, a webhook-triggered script) and is trusted, matching how the
    core admin handler treats user-less calls. The owner and the default
    "Users" group hold control on everything, so only a restricted policy —
    a read-only account or a hand-made scoped group — can be denied here.
    """
    if not call.context.user_id:
        return
    user = await hass.auth.async_get_user(call.context.user_id)
    if user is None:
        raise UnknownUser(context=call.context)
    for entity_id in entity_ids:
        if not user.permissions.check_entity(entity_id, POLICY_CONTROL):
            raise Unauthorized(
                context=call.context,
                entity_id=entity_id,
                permission=POLICY_CONTROL,
            )
