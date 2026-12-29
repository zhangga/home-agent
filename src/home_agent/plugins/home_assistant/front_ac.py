"""The only HA write supported by home_car. No generic service or user-supplied target."""

import json
import re
from collections.abc import Callable
from http.client import HTTPException
from urllib.parse import urlsplit

from .. import PluginError
from . import client, lixiang

_ENDPOINT = "/api/services/lixiang_auto/home_agent_front_ac?return_response"
_ENTITY = re.compile(r"climate\.[a-z0-9_]{1,255}")


def resolve(reader: lixiang.Reader, vehicle: str, writer: str) -> str:
    """Require one enabled front entity on the exact entry, device and VIN route of the sensors."""
    rows = client.registry(reader.base, reader.token, reader.authorize)
    car = lixiang.vehicles(rows).get(vehicle)
    if not car or car != reader.cars.get(vehicle) or not {"online_status", "ac_on", "ac_set_temp",
                                                         "battery_level"} <= car.entities.keys():
        raise PluginError("车辆映射已变化或缺少回读传感器，请先核对绑定。")
    anchors = [r for r in rows if r.get("entity_id") == car.entities["ac_on"]]
    if len(anchors) != 1:
        raise PluginError("空调开关归属不唯一。")
    anchor = anchors[0]
    uid = anchor["unique_id"].removesuffix("_ac_on") + "_climate_front"
    targets = [r for r in rows if r.get("platform") == "lixiang_auto" and r.get("unique_id") == uid]
    if len(targets) != 1:
        raise PluginError("请核对 HA 中这辆 i6 的前排空调实体及控制扩展。")
    row = targets[0]
    entity = row.get("entity_id")
    if (row.get("disabled_by") is not None or not isinstance(entity, str) or not _ENTITY.fullmatch(entity)
            or any(row.get(k) != anchor[k] for k in ("device_id", "config_entry_id"))
            or sum(r.get("entity_id") == entity for r in rows) != 1):
        raise PluginError("前排空调归属不明或已禁用。")
    reader.authorize()
    state = client._get(client.origin(reader.base), client.token_value(writer), "/api/states/" + entity)
    if (not state or state.get("entity_id") != entity or state.get("state") not in ("off", "auto", "heat", "cool")
            or not isinstance(state.get("attributes"), dict) or state["attributes"].get("home_agent_front_ac") != "v1"):
        raise PluginError("前排空调控制未就绪，请核对 HA 扩展、平台及独立控制权限。")
    return entity


def submit(base: str, token: str, vehicle: str, entity: str, action: str,
           temperature: int | None, authorize: Callable[[], None]) -> str:
    """One bounded POST. A lost response may follow a successful dispatch. Never retry."""
    if (not _ENTITY.fullmatch(entity) or not re.fullmatch("[a-f0-9]{16}", vehicle)
            or action not in ("on", "off", "set_temperature")
            or (action == "off" and temperature is not None)
            or (action != "off" and (type(temperature) is not int or not 16 <= temperature <= 30))):
        raise PluginError("不支持此空调操作。")
    url = urlsplit(client.origin(base))
    headers = {"Authorization": "Bearer " + client.token_value(token), "Content-Type": "application/json"}
    body = {"entity_id": entity, "vehicle": vehicle, "action": action}
    if temperature is not None:
        body["temperature"] = temperature
    connection = client.HTTPSConnection if url.scheme == "https" else client.HTTPConnection
    conn = connection(url.hostname, url.port, timeout=5)
    try:
        authorize()
        conn.request("POST", _ENDPOINT, body=json.dumps(body).encode(), headers=headers)
        with conn.getresponse() as response:
            if response.status in (400, 401, 403, 404):
                return "rejected"
            if response.status == 200:
                payload = response.read(65537)
                if len(payload) <= 65536:
                    result = json.loads(payload)
                    reply = result.get("service_response") if isinstance(result, dict) else None
                    if reply == {entity: {"submitted": True}} and reply[entity]["submitted"] is True:
                        return "submitted"
    except (OSError, HTTPException, ValueError, RecursionError):
        pass
    finally:
        conn.close()
    return "unknown"
