"""The bridge gives a device its timezone, because nothing else ever does.

A D4SH provisioned in Europe/Amsterdam reported timezone 0 and only its
locale. We answered 1 in `dev_device_info`, but the firmware's clock moves only
on `property.set{timezone}` with a STRING value, so it stayed on UTC and fired
a 09:00 meal at 10:00.
"""
import json

from petkit_local.devices.registry import DeviceRegistry
from petkit_local.mqtt.bridge import MQTTBridge
from petkit_local.utils.timeutil import offset_hours_for_locale
from tests._fakes import FakeMqttClient


def _bridge(locale="Europe/Amsterdam"):
    reg = DeviceRegistry()
    dev = reg.get_or_create(petkit_id=7, device_type="d4sh", serial_number="SN")
    dev.config["reported_timezone"] = 0
    dev.config["locale"] = locale
    dev.mqtt_connected_at = 1000.0
    bridge = MQTTBridge(reg)
    bridge._client = FakeMqttClient()
    return dev, bridge


def _timezone_sets(bridge):
    out = []
    for topic, payload, _ in bridge._client.published:
        body = json.loads(payload)
        if topic.endswith("/thing/service/property/set") and "timezone" in body["params"]:
            out.append(body["params"]["timezone"])
    return out


async def test_the_zone_is_pushed_as_a_string_once_per_session():
    dev, bridge = _bridge()
    await bridge._sync_device_clock(dev)
    await bridge._sync_device_clock(dev)
    sent = _timezone_sets(bridge)
    assert len(sent) == 1
    # A JSON number is a silent no-op on this firmware.
    assert isinstance(sent[0], str)
    assert float(sent[0]) == dev.timezone_offset
    if offset_hours_for_locale("Europe/Amsterdam") is not None:  # no tz database on Windows
        assert dev.timezone_offset in (1.0, 2.0)  # CET or CEST, never the reported 0


async def test_a_new_session_or_a_new_offset_sends_it_again():
    dev, bridge = _bridge()
    await bridge._sync_device_clock(dev)
    dev.mqtt_connected_at = 2000.0          # the device reconnected
    await bridge._sync_device_clock(dev)
    dev.config["timezone"] = 5.75           # the offset changed (override, DST)
    await bridge._sync_device_clock(dev)
    assert _timezone_sets(bridge)[1:] == [_timezone_sets(bridge)[0], "5.75"]


async def test_no_broker_connection_sends_nothing_and_does_not_raise():
    dev, bridge = _bridge()
    bridge._client = None
    await bridge._sync_device_clock(dev)
