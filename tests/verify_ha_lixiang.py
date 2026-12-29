"""Opt-in integration test. Use a disposable HA venv, see docs/plugins.md."""

import asyncio
import json
import logging
import os
import select
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from contextlib import ExitStack, closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

PIN = "0b480217c7bcc1c5f37b86625a4ec108ac1934ee"
DOMAIN = "lixiang_auto"
LOCAL = "127.0.0.1"
ROOT = Path(__file__).resolve().parents[1]
CST = timezone(timedelta(hours=8))


def loopback_only(event, args):
    if event in {"socket.bind", "socket.connect", "socket.sendto"}:
        address = args[1]
        if isinstance(address, tuple) and (address[0] != LOCAL or address[1] in {8765, 11434, 12345, 18123}):
            raise PermissionError("Integration test only allows isolated IPv4 loopback")
    if event == "socket.getaddrinfo" and args[0] not in (LOCAL, None):
        raise PermissionError("External DNS disabled in integration test")


def no_network(event, _args):
    if event in {"socket.bind", "socket.connect", "socket.sendto", "socket.getaddrinfo", "subprocess.Popen"}:
        raise PermissionError("Offline climate checks cannot use the network or start processes")


async def climate_offline():
    """Check upstream decisions on synthetic inputs. Never construct a client or start HA."""
    from custom_components.lixiang_auto import climate, gate, li_api

    class OfflineRoute:
        # Only the pinned upstream's pure platform and routing methods. No credentials or transport.
        _platform_from_vss = staticmethod(li_api.LiApiClient._platform_from_vss)
        _hmi_platform = li_api.LiApiClient._hmi_platform
        mesh_all_commands = li_api.LiApiClient.mesh_all_commands
        _use_send_command_channel = li_api.LiApiClient._use_send_command_channel

        def __init__(self, platform, mesh):
            self._last_vss = {"hu_diag": {"value": {"hmi_platform": platform}}}
            self.mesh_enabled = mesh
            self._guard = SimpleNamespace(snapshot=lambda: "synthetic")
            self.wakeup = Mock()
            self.send_command_raw = Mock(return_value={"requestId": "synthetic"})
            self._mesh_command = Mock()

    assert OfflineRoute(None, False)._hmi_platform() == ""
    for platform, mesh, expected in (
        ("6", False, "http"), (6, True, "http"), ("1", False, "blocked"), ("1", True, "mesh"),
    ):
        route = OfflineRoute(platform, mesh)
        try:
            li_api.LiApiClient.send_command(route, climate.CMD_AC, {}, poll=False)
        except li_api.LiChannelNotSupported:
            assert expected == "blocked"
        else:
            assert expected != "blocked"
        assert route.wakeup.call_count == route.send_command_raw.call_count == int(expected == "http")
        assert route._mesh_command.call_count == int(expected == "mesh")
    print("PASS synthetic AC routes: 6 uses HTTP with default wake, 1 requires LiMesh.")

    options = {"enable_control": False}
    vss = {"ac_on": {"value": 0, "ts": "2025-01-01 10:00:00"}, "ac_set_temp": {"value": 20}}
    coord = SimpleNamespace(data={"vss": vss}, _entry=SimpleNamespace(options=options),
                            last_update_success=True, async_request_refresh=AsyncMock())

    def make_entity():
        entity = climate.LiCarClimate(coord, OfflineRoute("6", False), {}, "SYNTHETIC-ONLY-I6")
        entity._dispatch = AsyncMock()
        entity.async_write_ha_state = Mock()
        return entity

    entity = make_entity()
    try:
        await entity.async_turn_on()
    except gate.ControlDisabledError:
        pass
    else:
        raise AssertionError("Disabled control was not rejected")
    entity._dispatch.assert_not_awaited()
    options["enable_control"] = True  # This dictionary exists only inside the offline fixture.
    await entity.async_set_temperature(temperature=22)
    entity._dispatch.assert_not_awaited()
    assert entity._read_target_temperature() == 22 and vss["ac_set_temp"]["value"] == 20
    await entity.async_turn_on()
    payload = entity._dispatch.await_args.args[0]
    assert (payload["acCtrlType"], payload["acCtrlValue"], payload["acCtrlTemp"]) == ("frtACSw", "ON", 22)
    before = entity._ac_switch_sample()
    vss["ac_on"]["value"] = 1
    assert not await entity._confirm_ac_switch(before, True)
    vss["ac_on"]["ts"] = "2025-01-01 10:00:10"
    assert await entity._confirm_ac_switch(before, True)
    await entity.async_set_temperature(temperature=23)
    assert entity._dispatch.await_args.args[0]["acCtrlTemp"] == 23
    await entity.async_turn_off()
    assert entity._dispatch.await_args.args[0]["acCtrlValue"] == "OFF"
    assert entity._dispatch.await_count == 3
    print("PASS disabled gate, local-only preset while off, on/change/off, stale and newer readback.")

    # Unknown switch state is not the same as a known OFF state. Never use set_temperature as a probe.
    vss.clear()
    unknown = make_entity()
    assert unknown._ac_switch_sample() == (None, "")
    assert unknown._read_target_temperature() == climate.DEFAULT_TEMP
    await unknown.async_set_temperature(temperature=22)
    assert unknown._dispatch.await_args.args[0]["acCtrlValue"] == "ON"
    heat, cool = make_entity(), make_entity()
    await heat.async_set_hvac_mode(climate.HVACMode.HEAT)
    await cool.async_set_hvac_mode(climate.HVACMode.COOL)
    assert heat._dispatch.await_count == cool._dispatch.await_count == 1
    assert heat._dispatch.await_args == cool._dispatch.await_args
    print("PASS missing data: fallback target, possible activation on temperature change, same heat/cool payload.")


def vehicle(model="i6", level=63):
    now = datetime.now(CST)
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    raw = {
        "battery_level": level, "range_elec_cltc": 380, "range_elec_wltc": 335,
        "charge_status": 3, "charge_remain_time": 42, "charge_gun_ac": 2, "charge_gun_dc": 0,
        "ac_on": 0, "ac_set_temp": 21.5, "inside_temp": 22.5, "outside_temp": 9,
    }
    for seat in ("main", "copilot", "back_left", "back_right"):
        raw.update({"door_" + seat: 0, "lock_" + seat: 0, "window_" + seat: 0})
    raw.update(lock_main=1, door_copilot=1, window_back_right=17)
    name = {"zh": f"理想{model} Max", "en": f"Li Auto {model} Max", "model": f"理想{model} Max", "spu": f"理想{model}"}
    vss = {k: {"value": v, "ts": stamp} for k, v in raw.items()}
    vss["ac_on"]["ts"] = "2025-05-04 10:10:10"
    vss["ac_set_temp"]["ts"] = "2025-05-02 08:01:02"
    return {
        "vehicle_status": 1, "vehicle_name_info": name,
        "basics": {"vehicleInfo": {"车型": name["model"], "vehicleStatus": 1,
                                   "carSeries": f"理想{model}", "spu": name["spu"]}},
        "vss": vss,
        "vss_polled_at": stamp,
    }


class HomeAgent:
    """Run the worktree's real Python 3.11 launcher and generated stdio mount."""

    def __init__(self, root):
        self.root = root
        self.db = root / "household.db"
        self.ovsa = root / "ovsa"
        self.ovsa.mkdir()
        self.ovsa.joinpath("config.json").write_text(json.dumps({"agents": [
            dict(id="homeagent", channel="home-voice", primaryRuntime="codex"),
        ]}))
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("CREATE TABLE household_state(key, value);"
                             "INSERT INTO household_state VALUES('guest_mode','0');")

    def guest(self, enabled):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE household_state SET value=? WHERE key='guest_mode'", (str(int(enabled)),))

    def execute(self, command, stdin):
        env = {"HOME": str(self.root), "PATH": os.defpath, "PYTHONUTF8": "1"}
        result = subprocess.run(command, cwd=self.root, input=stdin, capture_output=True,
                                timeout=30, text=True, env=env)
        if result.returncode:
            raise AssertionError(result.stderr[:350] if not stdin else "Check the isolated launcher")
        return result.stdout

    def cli(self, *args, stdin=""):
        command = [ROOT / "scripts/home-plugins.sh", "--db", self.db, "--ovsa-dir", self.ovsa, *args]
        return json.loads(self.execute(command, stdin))

    def setup(self, port, token):
        self.cli("home_assistant", "enable")
        self.cli("home_assistant", "configure", "--url", f"http://{LOCAL}:{port}", "--token-stdin", stdin=token)
        self.cli("home_car", "enable")
        cars = self.cli("home_car", "discover")["vehicles"]
        assert len(cars) == 1 and cars[0]["battery"] == 63
        assert len(cars[0]["deviceSuffix"]) == 6
        self.cli("home_car", "bind", "--vehicle", cars[0]["id"], "--control-disabled")
        self.vehicle = cars[0]["id"]
        self.cli("home_car", "grant", "homeagent")
        path = self.ovsa / "workspaces/homeagent/.codex/config.toml"
        mount = tomllib.loads(path.read_text())["mcp_servers"]["home_car"]
        self.command = [mount["command"], *mount["args"]]
        assert token not in path.read_text() and token not in (self.root / "plugins/home_car/settings.json").read_text()

    def add_owner(self):
        manifest = self.ovsa / "config.json"
        agents = json.loads(manifest.read_text())
        agents["agents"].append(dict(id="driver", channel="weixin", primaryRuntime="codex"))
        manifest.write_text(json.dumps(agents))
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("CREATE TABLE members(id,role,instance_id);"
                             "INSERT INTO members VALUES('owner','adult','driver');")
        self.cli("home_car", "grant", "driver")
        path = self.ovsa / "workspaces/driver/.codex/config.toml"
        mount = tomllib.loads(path.read_text())["mcp_servers"]["home_car"]
        self.driver = [mount["command"], *mount["args"]]

    def browser(self):
        env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG") if k in os.environ}
        env.update(HOME_AGENT_TEST_I6=str(self.root / "plugins/home_assistant/settings.json"),
                   HOME_AGENT_TEST_I6_READBACK=str(int("--readback" in sys.argv[2:])),
                   npm_config_update_notifier="false", npm_config_offline="true",
                   HOME_AGENT_WEATHER_OFFLINE="1", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
        subprocess.run(["npm", "run", "test", "--", "plugins.spec.ts", "--grep", "i6", "--reporter=line"],
                       env=env, cwd=ROOT / "web", check=True, timeout=110)

    def _simulated_approval(self, command, stdin, arguments, approve):
        # This client exists only inside the test's synthetic HA. Do not auto-approve an arbitrary mount.
        if not __debug__ or "--control-simulated" not in sys.argv or command != self.driver:
            raise AssertionError("Interactive test client is limited to synthetic control scenarios")
        assert command[:5] == [str(ROOT / "scripts/home-plugins.sh"), "--db", str(self.db),
                               "--ovsa-dir", str(self.ovsa)]
        settings = json.loads((self.root / "plugins/home_assistant/settings.json").read_text())
        assert settings["config"]["url"] == f"http://{LOCAL}:{self.test_ha_port}"
        assert self.test_ha_port not in {8765, 11434, 12345, 18123}
        env = {"HOME": str(self.root), "PATH": os.defpath, "PYTHONUTF8": "1"}
        with subprocess.Popen(command, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env, text=True) as process:
            try:
                process.stdin.write(stdin)
                process.stdin.flush()
                raw = bytearray()
                while raw.count(b"\n") < 3:
                    if not select.select([process.stdout], [], [], 20)[0]:
                        raise AssertionError("Timed out waiting for the mock client form")
                    block = os.read(process.stdout.fileno(), 65536)
                    assert block and len(raw) < 256 * 1024
                    raw.extend(block)
                init, tools, request = map(json.loads, raw.splitlines())
                assert "car_climate" in init["result"]["instructions"]
                assert request["method"] == "elicitation/create", request.get("method")
                form = request["params"]
                assert form["requestedSchema"]["properties"]["approve"]["default"] is False
                assert {"on": "开启", "set_temperature": "调至", "off": "关闭"}[arguments["action"]] in form["message"]
                if "temperature" in arguments:
                    assert f'{arguments["temperature"]}°C' in form["message"]
                decision = {"action": "accept", "content": {"approve": True}} if approve else {"action": "decline"}
                response = dict(jsonrpc="2.0", id=request["id"], result=decision)
                rest, _ = process.communicate(json.dumps(response) + "\n", timeout=20)
                assert process.returncode == 0
                return tools["result"], json.loads(rest)["result"]
            finally:
                if process.poll() is None:
                    process.kill()

    def mcp(self, name="car_status", *, blocked=False, owner=False, approve=True, **arguments):
        messages = [
            {"id": 0, "method": "initialize", "params": {"capabilities": {"elicitation": {"form": {}}}}},
            {"id": 1, "method": "tools/list", "params": {}},
            {"id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
        ]
        stdin = "".join(json.dumps(dict(msg, jsonrpc="2.0")) + "\n" for msg in messages)
        command = self.driver if owner else self.command
        if owner and name == "car_climate" and not blocked:
            tools, call = self._simulated_approval(command, stdin, arguments, approve)
        else:
            _, tools, call = [json.loads(line)["result"] for line in self.execute(command, stdin).splitlines()]
        if blocked:
            assert call.get("isError")
            return
        expected = ["car_status", "car_climate", "car_command_status"] if owner else ["car_status"]
        assert [t["name"] for t in tools["tools"]] == expected
        text = call["content"][0]["text"]
        assert not call.get("isError"), text
        assert not any(word in text for word in ("SYNTHETIC", "entity_id", "latitude", "longitude",
                                                 "device_id", "deviceSuffix"))
        return json.loads(text)


async def run(root, readback, control=False):
    from aiohttp.resolver import ThreadedResolver
    from homeassistant import bootstrap, config_entries, core, loader
    from homeassistant.auth.const import GROUP_ID_READ_ONLY
    from homeassistant.components.websocket_api.connection import ActiveConnection
    from homeassistant.helpers import aiohttp_client, entity_registry

    with socket.socket() as sock:
        sock.bind((LOCAL, 0))
        port = sock.getsockname()[1]
    config = {
        "homeassistant": {"time_zone": "Asia/Shanghai", "unit_system": "metric", "country": "CN"},
        "http": {"server_host": [LOCAL], "server_port": port},
        "api": {}, "websocket_api": {}, "config": {},
    }
    hass = core.HomeAssistant(str(root / "ha"))
    hass.config.skip_pip = True
    # HA's normal DNS resolver starts multicast discovery on every interface.
    hass.data[aiohttp_client.DATA_RESOLVER] = ThreadedResolver()
    loader.async_setup(hass)
    frame = vehicle()
    frames = {"SYNTHETIC-ONLY-I6": frame}
    agent = HomeAgent(root)
    requests, commands = [], []

    async def audit(request, _response):
        requests.append((request.method, request.path))

    handle = ActiveConnection.async_handle

    def track(self, msg):
        commands.append(msg["type"])
        return handle(self, msg)

    async def fake_update(client):
        # Upstream compares successive frames. Each poll must own its nested VSS values.
        return deepcopy(frames[client._vin])

    async def add_vehicle(vin):
        entry = config_entries.ConfigEntry(
            domain=DOMAIN, version=1, minor_version=1, title=vin, source="user",
            unique_id=vin, discovery_keys=MappingProxyType({}), subentries_data=[],
            data={"vin": vin, "hac_key": "dummy", "key_id": "dummy",
                  "x_chj_deviceid": "dummy", "app_token": "dummy"},
            options={"enable_control": False},
        )
        await hass.config_entries.async_add(entry)
        assert entry.state is config_entries.ConfigEntryState.LOADED, (entry.state, entry.reason)
        assert entry.options["enable_control"] is False
        return entry

    try:
        with patch.object(bootstrap, "DEFAULT_INTEGRATIONS", {"network"}):
            assert await bootstrap.async_from_config_dict(config, hass)
        from custom_components.lixiang_auto.client import LiCarClient

        with ExitStack() as patches:
            patches.enter_context(patch.object(LiCarClient, "update", fake_update))
            patches.enter_context(patch.object(ActiveConnection, "async_handle", track))
            if control:
                api = synthetic_climate(patches)
            entry = await add_vehicle("SYNTHETIC-ONLY-I6")
            await hass.auth.async_create_user("Temporary owner")
            user = await hass.auth.async_create_user("Reader", group_ids=[GROUP_ID_READ_ONLY], local_only=True)
            assert not user.is_admin
            refresh = await hass.auth.async_create_refresh_token(user, client_id=f"http://{LOCAL}:{port}/")
            token = hass.auth.async_create_access_token(refresh)
            hass.http.app.on_response_prepare.append(audit)
            await hass.async_start()
            await hass.async_block_till_done()
            coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
            registry = entity_registry.async_get(hass)
            rows = entity_registry.async_entries_for_config_entry(registry, entry.entry_id)
            allowed = {r.entity_id for r in rows if r.unique_id.split("_", 3)[-1] in {*frame["vss"], "online_status"}}
            assert len(allowed) == (24 if readback else 23), len(allowed)
            battery = next(r.entity_id for r in rows if r.unique_id.endswith("_battery_level"))
            attrs = hass.states.get(battery).attributes
            assert attrs["车系"] == attrs["车型"] == "理想i6"
            print("Loaded", len(rows), "entities. Checking", len(allowed), "allowlisted signals.")
            agent.test_ha_port = port
            await asyncio.to_thread(agent.setup, port, token)
            result = await asyncio.to_thread(agent.mcp)
            signals = result["signals"]
            assert len(signals) == 24
            expected = {
                "battery_level": 63, "range_elec_cltc": 380, "range_elec_wltc": 335,
                "charge_status": "充电中", "charge_remain_time": 42, "inside_temp": 22.5, "outside_temp": 9,
                "charge_gun_ac": "已插入", "charge_gun_dc": "未插入", "window_back_right": 17,
                "ac_on": "关闭" if readback else None, "ac_set_temp": 21.5,
                "lock_main": "未锁", "lock_copilot": "已锁", "door_copilot": "打开", "door_main": "关闭",
            }
            for key, value in expected.items():
                assert signals[key]["value"] == value, (key, signals[key])
            assert signals["battery_level"]["quality"] == "fresh"
            assert signals["lock_main"]["quality"] == "undated"
            print("PASS real HA -> CLI discovery & binding -> stdio MCP. Simulated 63%, CLTC 380 km, WLTC 335 km.")
            if control:
                front = next(r.entity_id for r in rows if r.unique_id.endswith("_climate_front"))
                await control_scenarios(hass, entry, coordinator, agent, frame, api, front, port, user.id)
                assert commands and set(commands) == {"config/entity_registry/list"}
                paths = {"/api/", "/api/core/state", "/api/websocket"} | {"/api/states/" + e for e in allowed | {front}}
                assert all(path in paths for method, path in requests if method == "GET")
                writes = [(method, path) for method, path in requests if method != "GET"]
                assert writes == [("POST", "/api/services/lixiang_auto/home_agent_front_ac")] * 3, writes
                print("PASS exactly 3 simulated requests. No other services, no wake, no forced refresh.")
                return
            if "--web" in sys.argv[2:]:
                await asyncio.to_thread(agent.browser)
            await climate_readback(agent, coordinator, frame, requests, readback)
            # Add a different model and a second i6, then rename the bound battery sensor in HA.
            for model, level in (("L6", 90), ("i6", 21)):
                vin = f"SYNTHETIC-OTHER-{model}"
                frames[vin] = vehicle(model, level)
                other = await add_vehicle(vin)
                keys = {"online_status", "battery_level"} if model == "i6" else {"online_status"}
                others = entity_registry.async_entries_for_config_entry(registry, other.entry_id)
                allowed.update(r.entity_id for r in others if r.unique_id.split("_", 3)[-1] in keys)
            await hass.async_block_till_done()
            candidates = (await asyncio.to_thread(agent.cli, "home_car", "discover"))["vehicles"]
            assert sorted(c["battery"] for c in candidates) == [21, 63]
            battery = next(r.entity_id for r in rows if r.unique_id.endswith("_battery_level"))
            renamed = "sensor.user_selected_alias"
            registry.async_update_entity(battery, new_entity_id=renamed)
            await hass.async_block_till_done()
            allowed.add(renamed)
            result = await asyncio.to_thread(agent.mcp, fields=["battery"])
            assert result["signals"]["battery_level"]["value"] == 63
            assert ("GET", "/api/states/" + renamed) in requests
            print("PASS two i6 vehicles, L6 excluded, binding retained across entity rename.")
            await scenarios(agent, coordinator, frame, requests)
            assert commands and set(commands) == {"config/entity_registry/list"}
            paths = {"/api/", "/api/core/state", "/api/websocket"} | {"/api/states/" + e for e in allowed}
            assert requests and all(method == "GET" and path in paths for method, path in requests)
            print("PASS", len(requests), "GETs,", len(commands), "registry reads, no vehicle commands.")
    finally:
        await hass.async_stop(force=True)


def synthetic_transport():
    """Run the upstream command builder with a mock in place of every transport and credential."""
    from custom_components.lixiang_auto import li_api

    api = Mock(spec_set=["_hmi_platform", "_use_send_command_channel", "wakeup", "send_command", "mesh_enabled",
                         "_guard", "mesh_all_commands", "send_command_raw", "_last_cmd_key", "_vin",
                         "_get_vat_token", "_get_mesh_token", "_signed_call_raw", "_signed_call", "invalidate_tokens"])
    api._vin = "SYNTHETIC-ONLY-I6"
    api._guard = Mock(spec_set=["snapshot", "assert_current"])
    api._hmi_platform.return_value = "6"
    api._use_send_command_channel.return_value = False
    api.mesh_enabled = False
    api.wakeup.side_effect = AssertionError("Unexpected wake")
    api.mesh_all_commands.return_value = False
    api.send_command.side_effect = lambda *a, **kw: li_api.LiApiClient.send_command(api, *a, **kw)
    api.send_command_raw.side_effect = lambda *a, **kw: li_api.LiApiClient.send_command_raw(api, *a, **kw)
    api._get_vat_token.return_value = api._get_mesh_token.return_value = "dummy"
    api._signed_call.side_effect = AssertionError("Retry-capable sender must not be used")
    api._signed_call_raw.return_value = {"requestId": "synthetic"}
    return api


def synthetic_climate(patches):
    """Inject a transport with no cloud implementation or account into the real front entity."""
    from custom_components.lixiang_auto import climate, li_api

    for failure in (li_api.LiApiError("HTTP 401"), li_api.LiApiError("100005"), TimeoutError()):
        failing = synthetic_transport()
        failing._signed_call_raw.side_effect = failure
        try:
            failing.send_command(climate.CMD_AC, {}, wake=False, poll=False, single_attempt=True)
        except (li_api.LiApiError, TimeoutError) as error:
            assert error is failure
        else:
            raise AssertionError("Expected simulated transport failure")
        failing._signed_call_raw.assert_called_once()
        failing.invalidate_tokens.assert_not_called()
        failing.wakeup.assert_not_called()
    print("PASS offline transport errors: 401, signature rejection and timeout each tried exactly once.")
    api = synthetic_transport()
    original = climate.async_setup_entry

    async def setup(hass, entry, add):
        data = hass.data[DOMAIN][entry.entry_id]
        assert data.get("li_api") is None
        with patch.dict(data, li_api=api):
            await original(hass, entry, add)

    patches.enter_context(patch.object(climate, "async_setup_entry", setup))
    return api


async def control_scenarios(hass, entry, coordinator, agent, frame, api, front, port, reader_id):
    from homeassistant.auth.const import GROUP_ID_USER
    from homeassistant.core import Context
    from homeassistant.exceptions import ServiceValidationError, Unauthorized

    assert not hass.states.get(front).attributes.get("home_agent_front_ac")
    await asyncio.to_thread(agent.add_owner)
    await asyncio.to_thread(agent.mcp, "car_climate", action="on", owner=True, blocked=True)
    driver = await hass.auth.async_create_user("Synthetic driver", group_ids=[GROUP_ID_USER], local_only=True)
    refresh = await hass.auth.async_create_refresh_token(driver, client_id=f"http://{LOCAL}:{port}/")
    writer = hass.auth.async_create_access_token(refresh)
    assert not driver.is_admin

    async def blocked_at_ha(user=driver.id, **changes):
        data = dict(entity_id=front, vehicle=agent.vehicle, action="on", temperature=22)
        data.update(changes)
        if data.get("temperature") is None:
            data.pop("temperature", None)
        try:
            await hass.services.async_call(DOMAIN, "home_agent_front_ac", data, context=Context(user_id=user),
                                           blocking=True, return_response=True)
        except (ServiceValidationError, Unauthorized):
            api.send_command.assert_not_called()
            return
        raise AssertionError("HA must independently reject unsafe commands")

    await blocked_at_ha()  # Explicit integration switch still off.
    hass.config_entries.async_update_entry(entry, options={"enable_control": True})
    frame["vss"]["ac_on"]["ts"] = frame["vss_polled_at"]
    await coordinator.async_refresh()
    assert hass.states.get(front).attributes["home_agent_front_ac"] == "v1"
    await blocked_at_ha(user=reader_id)
    await blocked_at_ha(user=None)
    await blocked_at_ha(vehicle="f" * 16)
    await blocked_at_ha(action="set_temperature")
    data = coordinator.data
    now = datetime.now(CST)
    for field, change in (
        (data, dict(vehicle_status=0)),
        (data["basics"]["vehicleInfo"], dict(carSeries="L6")),
        (data["vss"]["ac_on"], dict(ts="2000-01-01 00:00:00")),
        (data["vss"]["ac_on"], dict(value=1)),
        (data["vss"]["battery_level"], dict(value=14)),
        (data["vss"]["battery_level"], dict(ts=(now - timedelta(days=8)).strftime("%Y-%m-%d %H:%M:%S"))),
        (data["vss"]["battery_level"], dict(computed=True)),
    ):
        with patch.dict(field, change):
            await blocked_at_ha()
    with patch.dict(data["vss"]["ac_on"], value=1, ts=(now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")):
        await blocked_at_ha(action="set_temperature", temperature=24)
    with patch.dict(data["vss"]["ac_on"], value=1, ts=(now - timedelta(hours=25)).strftime("%Y-%m-%d %H:%M:%S")):
        await blocked_at_ha(action="off", temperature=None)
    for platform in ("", "1"):
        api._hmi_platform.return_value = platform
        await blocked_at_ha()
    api._hmi_platform.return_value = "6"
    with patch.object(api, "_vin", "SYNTHETIC-OTHER-I6"):
        await blocked_at_ha()
    print("PASS HA independently rejects unauthorized, misbound, offline, expired or unsafe requests.")
    # Simulate overnight parking: ac_on 12h old, battery 6h old (report-on-change signals).
    frame["vss"]["ac_on"]["ts"] = (now - timedelta(hours=12)).strftime("%Y-%m-%d %H:%M:%S")
    frame["vss"]["battery_level"]["ts"] = (now - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
    await coordinator.async_refresh()
    status = await asyncio.to_thread(agent.cli, "home_car", "enable-climate", "driver", "--vehicle",
                                     agent.vehicle, "--confirm", "--token-stdin", stdin=writer)
    assert status["settings"]["climateOwner"] == "driver" and writer not in str(status)
    await asyncio.to_thread(agent.mcp, "car_climate", action="on", blocked=True)
    await asyncio.to_thread(agent.mcp, "car_climate", owner=True, action="set_temperature", temperature=22, blocked=True)
    await asyncio.to_thread(agent.mcp, "car_climate", owner=True, action="on", wake=True, blocked=True)
    cancelled = await asyncio.to_thread(agent.mcp, "car_climate", owner=True, action="on", temperature=23, approve=False)
    assert cancelled["status"] == "cancelled"
    api.send_command.assert_not_called()

    async def report(key, value):
        # Only advance the synthetic frame. Vehicle timestamps have second precision.
        await asyncio.sleep(1.05)
        frame["vss"][key].update(value=value, ts=datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"))
        await coordinator.async_refresh()

    actions = [("on", 22), ("set_temperature", 24), ("off", None)]
    with patch.object(coordinator, "async_request_refresh", new_callable=AsyncMock) as refresh_spy:
        for index, (action, temp) in enumerate(actions, 1):
            args = {"action": action}
            if temp is not None:
                args["temperature"] = temp
            result = await asyncio.to_thread(agent.mcp, "car_climate", owner=True, **args)
            assert result["status"] == "submitted", result
            command = dict(acCtrlValue="OFF" if action == "off" else "ON", acCtrlType="frtACSw", acCountdownTimer="15")
            if temp is not None:
                command["acCtrlTemp"] = temp
            api.send_command.assert_called_with("remoteVehACSmartControl", command, wake=False, poll=False,
                                                single_attempt=True)
            api.send_command_raw.assert_called_with("remoteVehACSmartControl", command, single_attempt=True)
            assert api.send_command.call_count == api.send_command_raw.call_count == index
            assert api._signed_call_raw.call_count == index
            assert json.loads(api._signed_call_raw.call_args.args[2])["cmdData"] == command
            api._guard.assert_current.assert_called()
            api._signed_call.assert_not_called()
            await asyncio.to_thread(agent.mcp, "car_climate", owner=True, blocked=True, **args)

            async def check(expected):
                current = await asyncio.to_thread(agent.mcp, "car_command_status", owner=True,
                                                  command_id=result["command_id"])
                assert current["status"] == expected, current

            await check("pending")
            if action == "on":
                await report("ac_on", 1)
                await check("partial")
            if temp is not None:
                await report("ac_set_temp", temp)
            else:
                await report("ac_on", 0)
                # Mirror P3.2 on-vehicle behavior: target temp reverts shortly after turning off.
                frame["vss"]["ac_set_temp"].update(value=19, ts=datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"))
                await coordinator.async_refresh()
            await check("confirmed")
            if action == "on":
                # Simulate >5 min run before set_temperature: ac_on and battery stay at switch-on time.
                ten_min_ago = (datetime.now(CST) - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
                frame["vss"]["ac_on"]["ts"] = ten_min_ago
                frame["vss"]["battery_level"]["ts"] = ten_min_ago
                await coordinator.async_refresh()
            print("PASS simulated front AC", action, "submitted, duplicate blocked, new VSS confirmed.")
        refresh_spy.assert_not_called()
    await asyncio.to_thread(agent.cli, "home_car", "disable-climate")
    await asyncio.to_thread(agent.mcp, "car_climate", owner=True, blocked=True, action="on")
    assert writer not in (agent.root / "plugins/home_car/settings.json").read_text()
    api.wakeup.assert_not_called()
    assert api.send_command.call_count == 3


async def climate_readback(agent, coordinator, frame, requests, readback):
    # Only the synthetic coordinator is advanced here. The MCP itself must never refresh HA.
    start = len(requests)
    result = await asyncio.to_thread(agent.mcp, fields=["climate"])
    readings = result["signals"]
    assert set(readings) == {"online_status", "ac_on", "ac_set_temp", "inside_temp"}
    paths = [path for _, path in requests[start:] if path.startswith("/api/states/")]
    assert len(paths) == (4 if readback else 3), paths
    for key in ("ac_on", "ac_set_temp", "inside_temp"):
        if key == "ac_on" and not readback:
            assert readings[key]["quality"] == "missing" and "空调开关未知" in result["answer"]
            continue
        stamp = frame["vss"][key]["ts"]
        assert readings[key]["reportedAt"] == stamp.replace(" ", "T") + "+08:00"
        assert stamp in result["answer"]
    assert readings["ac_set_temp"]["quality"] == "stale"
    assert readings["inside_temp"]["quality"] == "fresh"
    if not readback:
        print("PASS stock integration: no switch inferred from climate or target temperature.")
        return
    assert readings["ac_on"]["quality"] == "stale" and "无法确认" in result["answer"]
    vss = frame["vss"]
    original = deepcopy(vss)
    vss["ac_on"].update(value="1", ts=frame["vss_polled_at"])
    await coordinator.async_refresh()
    readings = (await asyncio.to_thread(agent.mcp, fields=["climate"]))["signals"]
    assert readings["ac_on"]["value"] == "开启" and readings["ac_on"]["quality"] == "fresh"
    assert readings["ac_set_temp"]["quality"] == "stale"
    vss["ac_on"]["value"] = 2
    vss["ac_set_temp"].update(value=None, ts=frame["vss_polled_at"])
    vss["inside_temp"].update(value="NaN", ts=frame["vss_polled_at"])
    await coordinator.async_refresh()
    readings = (await asyncio.to_thread(agent.mcp, fields=["climate"]))["signals"]
    for key in ("ac_on", "ac_set_temp", "inside_temp"):
        assert readings[key]["quality"] == "missing" and "reportedAt" not in readings[key], readings[key]
    vss.pop("ac_on")
    vss["ac_set_temp"].update(value=26, ts="0")
    vss.pop("inside_temp")
    await coordinator.async_refresh()
    readings = (await asyncio.to_thread(agent.mcp, fields=["climate"]))["signals"]
    assert all(readings[k]["value"] is None for k in ("ac_on", "ac_set_temp", "inside_temp"))
    frame["vss"] = original
    print("PASS climate: independent VSS times, on/off, invalid, missing, no sticky/default values.")


async def scenarios(agent, coordinator, frame, requests):
    frame["vss"]["battery_level"]["ts"] = "2020-01-01 12:00:00"
    frame["vss"].pop("outside_temp")
    frame["vss"].pop("lock_back_right")
    await coordinator.async_refresh()
    signals = (await asyncio.to_thread(agent.mcp))["signals"]
    assert signals["battery_level"]["quality"] == "stale", signals["battery_level"]
    assert signals["inside_temp"]["quality"] == "fresh"
    # v1.8.14 keeps the last numeric value on signal loss but drops its report time.
    assert signals["outside_temp"]["quality"] == "undated", signals["outside_temp"]
    assert signals["outside_temp"]["value"] == 9
    assert signals["lock_back_right"]["quality"] == "missing"
    frame["unsupported_keys"] = {"outside_temp"}
    frame["vehicle_status"] = 0
    await coordinator.async_refresh()
    unavailable = await asyncio.to_thread(agent.mcp, fields=["temperature"])
    assert unavailable["signals"]["outside_temp"]["quality"] == "missing"
    offline = await asyncio.to_thread(agent.mcp, fields=["range"])
    assert offline["offline"] and offline["signals"]["range_elec_cltc"]["quality"] == "offline"
    assert set(offline["signals"]) == {"range_elec_cltc", "range_elec_wltc", "online_status"}
    count = len(requests)
    await asyncio.to_thread(agent.mcp, "car_control", blocked=True)
    await asyncio.to_thread(agent.mcp, blocked=True, refresh=True)
    await asyncio.to_thread(agent.mcp, blocked=True, fields=["climate"], wake=True)
    await asyncio.to_thread(agent.mcp, blocked=True, fields=["climate"], temperature=24)
    await asyncio.to_thread(agent.mcp, blocked=True, include_location=True)
    agent.guest(True)
    await asyncio.to_thread(agent.mcp, blocked=True)
    agent.guest(False)
    await asyncio.to_thread(agent.cli, "home_assistant", "disable")
    await asyncio.to_thread(agent.mcp, blocked=True)
    assert len(requests) == count
    print("PASS mixed timestamps, missing sensor, offline, forbidden actions, guest mode and revocation.")


def main():
    logging.basicConfig(level=logging.ERROR)
    checkout = Path(sys.argv[1]).resolve()
    revision = subprocess.check_output(["git", "-C", checkout, "rev-parse", "HEAD"], text=True).strip()
    if revision != PIN:
        raise SystemExit("Expected ha-lixiang v1.8.14")
    with tempfile.TemporaryDirectory(prefix="ha-i6-") as temp:
        root = Path(temp).resolve()
        os.environ["HOME"] = str(root)
        os.environ.pop("SUPERVISOR_CORE_API_SOCKET", None)
        # Start from the pinned archive. Optional readback changes only this disposable copy.
        archive = subprocess.check_output(["git", "-C", checkout, "archive", PIN, "custom_components/" + DOMAIN])
        with tarfile.open(fileobj=BytesIO(archive)) as source:
            source.extractall(root / "ha", filter="data")
        if "--climate-offline" in sys.argv[2:]:
            sys.addaudithook(no_network)
            sys.path.insert(0, str(root / "ha"))
            asyncio.run(climate_offline())
            return
        control = "--control-simulated" in sys.argv[2:]
        readback = "--readback" in sys.argv[2:] or control
        if readback:
            overlay = ROOT / "deploy/home-assistant/ha-lixiang-v1.8.14-readback.patch"
            subprocess.run(["git", "apply", overlay], cwd=root / "ha", check=True)
        if control:
            deploy = ROOT / "deploy/home-assistant"
            shutil.copyfile(deploy / "home_agent_front_ac.py", root / "ha/custom_components" / DOMAIN / "home_agent_front_ac.py")
            subprocess.run(["git", "apply", deploy / "ha-lixiang-v1.8.14-control.patch"], cwd=root / "ha", check=True)
        sys.addaudithook(loopback_only)
        from homeassistant import runner
        asyncio.run(run(root, readback, control), loop_factory=runner.create_event_loop)


if __name__ == "__main__":
    main()
