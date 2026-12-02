"""The Purobot Ultra's camera from Home Assistant: privacy and panning.

Both read from the T6's firmware (fw 951), not captured from PetKit:
Privacy is the firmware's "user home mode" over `property.set`
(`ha/commands.py::privacy_commands`), and panning is the message the app's
live view sends `ctrl`, sent by a small helper on the box (`ha/ptz.py`).
"""
from __future__ import annotations

import json

from aiohttp.test_utils import make_mocked_request

from petkit_local.devices import defaults
from petkit_local.devices.base import Device
from petkit_local.devices.registry import DeviceRegistry
from petkit_local.ha.categories import get_entities_for_device
from petkit_local.ha.commands import handle_ha_command, privacy_commands
from petkit_local.ha.discovery import discovery_topic
from petkit_local.ha.entities.selects import RETIRED_T6_SELECTS
from petkit_local.ha.publisher import HAPublisher
from petkit_local.ha.ptz import DEVICE_PATH, PTZ_BUTTONS, ptz_shell_command
from petkit_local.http.server import handle_device_tool
from petkit_local.utils.device_tools import PKPTZ, tool_path, tool_url
from tests._fakes import FakeMessage, FakeMqttClient

DEV = 30005690
API = "http://192.168.1.228/6/"


class _Sink:
    """The MQTT bridge as the router sees it: device commands and run_cmds."""

    def __init__(self):
        self.services, self.user_get = [], []

    async def publish_to_device(self, device, suffix, payload):
        self.services.append((suffix, payload))

    async def publish_user_get(self, device, payload):
        self.user_get.append(payload)
        return True


def _t6_publisher(api_url=API):
    reg = DeviceRegistry()
    dev = reg.get_or_create(DEV, "t6")
    dev.mqtt_connected = True
    dev.config.setdefault("settings", defaults.default_settings(dev))
    pub = HAPublisher(reg, {"api_url": api_url})
    pub._client = FakeMqttClient()
    pub._connected = True
    sink = _Sink()
    pub._commands.set_command_sink(sink)
    pub._commands.set_entities(DEV, get_entities_for_device(dev))
    return pub, dev, sink


async def _press(pub, key, payload="PRESS"):
    await pub._commands.handle_command(FakeMessage(f"petkit-local/{DEV}/cmd/{key}",
                                                   payload.encode()))


# --- privacy --------------------------------------------------------------------

def test_privacy_on_sends_camera_inward_before_home_mode():
    """`ctrl` acts on `homeMode` before it reads `cameraInward` and `noSound`
    from the same message, so in one message the first switch-on would neither
    turn the camera nor mute the microphone."""
    assert [c[1]["params"] for c in privacy_commands(True)] == [
        {"cameraInward": 1, "noSound": 1}, {"homeMode": 1}]
    assert [c[1]["params"] for c in privacy_commands(False)] == [{"homeMode": 0}]
    assert {c[0] for c in privacy_commands(True)} == {"property/set"}


def test_the_privacy_switch_remembers_itself_and_stays_out_of_device_info():
    dev = Device(device_type="t6", petkit_id=DEV, serial_number="SN")
    entity = {e.key: e for e in get_entities_for_device(dev)}["privacy_mode"]
    result = handle_ha_command(dev, entity, "ON")
    assert [c[1]["params"] for c in result] == [{"cameraInward": 1, "noSound": 1}, {"homeMode": 1}]
    assert dev.config["local"]["privacyMode"] == 1
    # `settings` is served back in dev_device_info; this must not be in it.
    assert "homeMode" not in dev.config.get("settings", {})
    handle_ha_command(dev, entity, "OFF")
    assert dev.config["local"]["privacyMode"] == 0


async def test_the_router_delivers_both_privacy_writes_in_order():
    pub, _, sink = _t6_publisher()
    await _press(pub, "privacy_mode", "ON")
    assert [p["params"] for _, p in sink.services] == [{"cameraInward": 1, "noSound": 1}, {"homeMode": 1}]


# --- panning --------------------------------------------------------------------

def test_left_is_minus_one():
    """Confirmed on a T6 by watching its stream: the first guess had it backwards."""
    assert PTZ_BUTTONS["camera_pan_left"] == (1, -1)
    assert PTZ_BUTTONS["camera_pan_right"] == (1, 1)
    assert PTZ_BUTTONS["camera_nudge_left"] == (0, -1)
    assert PTZ_BUTTONS["camera_nudge_right"] == (0, 1)


def test_a_pan_never_runs_a_partial_download():
    cmd = ptz_shell_command("http://h:80/tools/pkptz-mipsel", 1, -1)
    assert cmd.startswith(f"[ -x {DEVICE_PATH} ] ||")
    assert f"&& chmod +x {DEVICE_PATH}.part && mv {DEVICE_PATH}.part {DEVICE_PATH};" in cmd
    assert cmd.endswith(f"{DEVICE_PATH} 1 -1")


async def test_a_pan_button_runs_the_helper_on_the_box():
    pub, _, sink = _t6_publisher()
    await _press(pub, "camera_pan_left")
    assert sink.services == []  # not a thing/service command
    [sent] = sink.user_get
    text = json.dumps(sent)
    assert "http://192.168.1.228:80/tools/pkptz-mipsel" in text
    ptz_type, ptz_dir = PTZ_BUTTONS["camera_pan_left"]
    assert f"{DEVICE_PATH} {ptz_type} {ptz_dir}" in text


def test_two_privacy_writes_never_share_a_message_id():
    first, second = (c[1] for c in privacy_commands(True))
    assert first["id"] != second["id"]


async def test_the_panel_pans_and_sends_both_privacy_writes():
    """The panel's control API routes the same presses as Home Assistant."""
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from petkit_local.web.api.devices import api_send_command
    from petkit_local.web.hub import EventHub

    reg = DeviceRegistry()
    dev = reg.get_or_create(DEV, "t6")
    dev.mqtt_connected = True
    sink = _Sink()
    sink._client = object()  # what `_deliver` checks for a live bridge
    app = web.Application()
    app["registry"], app["hub"], app["bridge"] = reg, EventHub(), sink
    app["cfg"] = {"api_url": API}
    app.router.add_post("/api/devices/{id}/command", api_send_command)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        r = await client.post(f"/api/devices/{DEV}/command", json={"action": "camera_pan_right"})
        assert r.status == 200, await r.text()
        assert "/tmp/pkptz 1 1" in json.dumps(sink.user_get)

        r = await client.post(f"/api/devices/{DEV}/command",
                              json={"entity": "privacy_mode", "value": "ON"})
        assert r.status == 200, await r.text()
        assert [p["params"] for _, p in sink.services] == [{"cameraInward": 1, "noSound": 1}, {"homeMode": 1}]

        # And now that privacy is on, a pan says why it will not happen.
        r = await client.post(f"/api/devices/{DEV}/command", json={"action": "camera_pan_left"})
        assert r.status == 400
        assert "Privacy Mode" in (await r.json())["error"]
    finally:
        await client.close()


async def test_no_pan_while_privacy_is_on_and_none_without_an_api_url():
    pub, dev, sink = _t6_publisher()
    dev.config.setdefault("local", {})["privacyMode"] = 1
    await _press(pub, "camera_turn_around")
    assert sink.user_get == []

    pub, _, sink = _t6_publisher(api_url="")
    await _press(pub, "camera_nudge_right")
    assert sink.user_get == []


def test_only_the_t6_gets_the_camera_controls():
    keys = {"privacy_mode", "camera_pan_zone", *PTZ_BUTTONS}
    t6 = {e.key for e in get_entities_for_device(Device(device_type="t6", petkit_id=1))}
    assert keys <= t6
    for other in ("t5", "t4", "d4sh"):
        mine = {e.key for e in get_entities_for_device(Device(device_type=other, petkit_id=1))}
        assert not keys & mine, other


# --- the helper and where the box gets it ------------------------------------------

def test_the_helper_is_a_static_little_endian_mips_binary():
    with open(tool_path(PKPTZ), "rb") as f:
        data = f.read()
    assert data[:4] == b"\x7fELF"
    assert (data[4], data[5]) == (1, 1)  # 32-bit, little-endian
    assert int.from_bytes(data[18:20], "little") == 8  # EM_MIPS


def test_the_helper_url_is_the_api_host():
    assert tool_url(API, PKPTZ) == "http://192.168.1.228:80/tools/pkptz-mipsel"
    assert tool_url("http://10.0.0.2:8080/6/", PKPTZ) == "http://10.0.0.2:8080/tools/pkptz-mipsel"
    assert tool_url("", PKPTZ) is None
    assert tool_url(API, "dropbear-mipsel") is None


async def test_only_whitelisted_tools_are_served():
    ok = await handle_device_tool(make_mocked_request(
        "GET", "/tools/pkptz-mipsel", match_info={"filename": "pkptz-mipsel"}))
    assert ok.status == 200
    for name in ("dropbear-mipsel", "pkptz.c", "../../config.py"):
        r = await handle_device_tool(make_mocked_request(
            "GET", "/tools/x", match_info={"filename": name}))
        assert r.status == 404, name


# --- the retired Camera Position select ------------------------------------------

async def test_discovery_withdraws_the_camera_position_select():
    for device_type, withdrawn in (("t6", True), ("t5", False)):
        reg = DeviceRegistry()
        dev = reg.get_or_create(DEV, device_type)
        pub = HAPublisher(reg, {})
        pub._client = FakeMqttClient()
        pub._connected = True
        await pub.publish_discovery(dev)
        topic = discovery_topic(RETIRED_T6_SELECTS[0], DEV, "homeassistant")
        sent = {t: p for t, p, _ in pub._client.published}
        assert (sent.get(topic) == "") is withdrawn, device_type
        assert "camera_position" not in {e.key for e in get_entities_for_device(dev)}


# --- Pack without the double OK press --------------------------------------------

async def test_pack_runs_pktool_on_the_box_instead_of_the_start_service():
    """A remote `start_action` 8 waits for a double OK press on the box; the
    box's own pktool reaches ctrl without that page (`ha/device_shell.py`)."""
    pub, _, sink = _t6_publisher()
    await _press(pub, "pack_waste")
    assert sink.services == []
    assert "/app/bin/pktool start_action 8" in json.dumps(sink.user_get)


async def test_dump_litter_still_goes_through_the_start_service():
    """Dump Litter (`start_action` 1, empties the drum) keeps its MQTT command,
    and with it the box's one-press check that nobody is near the drum."""
    pub, _, sink = _t6_publisher()
    await _press(pub, "dump_litter")
    assert sink.user_get == []
    [(suffix, payload)] = sink.services
    assert (suffix, payload["params"]) == ("start", {"start_action": 1})
