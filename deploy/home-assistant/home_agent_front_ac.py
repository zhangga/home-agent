"""Optional HA-side entity service for ha-lixiang v1.8.14 and Home Assistant 2026.12.4.

Installed only in a separately prepared component. Does not change upstream service
handlers, access tokens, options or polling. No commands at import or setup.
"""

import hashlib
from datetime import datetime, timedelta, timezone
from functools import partial

import probatio as vol
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.service import async_register_platform_entity_service

from .const import CONF_ENABLE_CONTROL, CONF_VIN, DOMAIN
from .entity_helper import route_id_of_vin

_CST = timezone(timedelta(hours=8))
# Mirror car_climate.py: ac_on and battery_level report on change, not on every poll.
_AC_OFF_MAX_AGE = 30 * 86400
_AC_ADJUST_MAX_AGE = 2 * 3600
_AC_ON_MAX_AGE = 24 * 3600
_BATTERY_MAX_AGE = 7 * 86400


def register(hass):
    async_register_platform_entity_service(
        hass, DOMAIN, "home_agent_front_ac", entity_domain="climate",
        func=_submit, supports_response=SupportsResponse.ONLY,
        schema={
            vol.Required("vehicle"): str,
            vol.Required("action"): vol.In(("on", "off", "set_temperature")),
            vol.Optional("temperature"): vol.All(int, vol.Range(min=16, max=30)),
        },
    )


def enabled(entity):
    """Missing options, unknown platform, other models or non-HTTP routing must fail closed."""
    from .climate import LiCarClimate

    if not isinstance(entity, LiCarClimate):
        return False
    coordinator = entity.coordinator
    entry = getattr(coordinator, "_entry", None)
    data = coordinator.data or {}
    basics = data.get("basics")
    info = basics.get("vehicleInfo") if isinstance(basics, dict) else None
    if not isinstance(info, dict):
        return False
    series = str(info.get("carSeries") or info.get("spu") or "").strip().lower().removeprefix("理想").strip()
    vin = getattr(entity._api, "_vin", None)
    return (entry is not None and entry.options.get(CONF_ENABLE_CONTROL) is True
            and bool(vin) and vin == entry.data.get(CONF_VIN) and route_id_of_vin(vin) == entity._rid
            and series == "i6" and entity._api._hmi_platform() == "6"
            and not entity._api._use_send_command_channel())


def _sample(vss, key, max_age):
    sample = vss.get(key)
    if not isinstance(sample, dict):
        return None
    try:
        stamp = datetime.strptime(sample["ts"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=_CST)
        if 0 <= (datetime.now(_CST) - stamp).total_seconds() <= max_age and not sample.get("computed"):
            return sample.get("value")
    except (TypeError, ValueError, KeyError):
        pass
    return None


async def _submit(entity, call):
    from .climate import AC_COUNTDOWN, AC_TYPE_FRONT, CMD_AC

    data = call.data
    row = entity.registry_entry
    if (not call.context.user_id or not enabled(entity) or not entity.available or not row or not row.device_id
            or row.disabled_by is not None or row.entity_id != entity.entity_id or row.platform != DOMAIN
            or row.config_entry_id != entity.coordinator._entry.entry_id
            or row.unique_id != f"{DOMAIN}_{entity._rid}_climate_front"
            or data.get("entity_id") not in ([entity.entity_id], entity.entity_id)
            or data.get("action") not in ("on", "off", "set_temperature")
            or data.keys() - {"entity_id", "vehicle", "action", "temperature"}):
        raise ServiceValidationError("Front AC is not authorized or available")
    # Recheck the binding inside HA too. An alias can be reassigned after the last registry read.
    binding = f"{row.config_entry_id}/{row.device_id}/{entity._rid}"
    if hashlib.sha256(binding.encode()).hexdigest()[:16] != data["vehicle"]:
        raise ServiceValidationError("Front AC binding changed")
    snapshot = entity.coordinator.data
    vss = snapshot.get("vss") or {}
    action = data["action"]
    switch_max_age = {"on": _AC_OFF_MAX_AGE, "set_temperature": _AC_ADJUST_MAX_AGE, "off": _AC_ON_MAX_AGE}[action]
    switch = str(_sample(vss, "ac_on", switch_max_age)).strip().lower()
    expected = ("0", "0.0", "false") if action == "on" else ("1", "1.0", "true")
    if str(snapshot.get("vehicle_status")) != "1" or switch not in expected:
        raise ServiceValidationError("Online state or switch changed")
    command = {"acCtrlType": AC_TYPE_FRONT, "acCtrlValue": "OFF" if action == "off" else "ON",
               "acCountdownTimer": AC_COUNTDOWN}
    if action != "off":
        temp = data.get("temperature")
        try:
            battery = float(_sample(vss, "battery_level", _BATTERY_MAX_AGE))
        except (TypeError, ValueError, OverflowError):
            battery = -1
        if not 15 <= battery <= 100 or type(temp) is not int or not 16 <= temp <= 30:
            raise ServiceValidationError("Invalid temperature or battery unavailable")
        command["acCtrlTemp"] = temp
    elif "temperature" in data:
        raise ServiceValidationError("Off takes no temperature")
    # The stock climate methods can wake, stage a preset, update optimistic state and request a refresh.
    # Use the component's native sender with neither wake nor result polling and no extra app retry.
    try:
        result = await entity.hass.async_add_executor_job(
            partial(entity._api.send_command, CMD_AC, command, wake=False, poll=False, single_attempt=True)
        )
    except Exception:
        # Upstream exceptions may embed raw account or vehicle responses. Do not echo them.
        return {"submitted": False}
    return {"submitted": bool(isinstance(result, dict) and result.get("requestId"))}
