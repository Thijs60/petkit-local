"""`--mqtt-acl`: who may connect without a device identity, and which topics a
device may touch — exercised against the real embedded broker, not a fake.

Today's default is left exactly as it was (the last test), because the ACL is
opt-in: a topic shape nobody has seen yet would be refused.
"""
import asyncio
import socket
import time
from types import SimpleNamespace

import pytest
from amqtt.client import MQTTClient
from amqtt.mqtt.constants import QOS_0

from petkit_local.devices.registry import DeviceRegistry
from petkit_local.mqtt.acl import device_may_use, is_loopback
from petkit_local.mqtt.auth import AliyunAuthPlugin, compute_aliyun_sign
from petkit_local.mqtt.broker import start_broker

SUBACK_REFUSED = 0x80


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _registry():
    reg = DeviceRegistry()
    devices = []
    for pid, dn in ((1, "box"), (2, "feeder")):
        d = reg.get_or_create(petkit_id=pid, device_type="t5", serial_number=f"SN{pid}")
        d.mqtt_device_name = dn
        devices.append(d)
    return reg, devices


async def _device_client(port, device):
    """Connect exactly as the firmware does: Aliyun client id, signed password."""
    pk, dn, ts = device.mqtt_product_key, device.mqtt_device_name, str(int(time.time()))
    client_id = f"{pk}.{dn}|timestamp={ts},securemode=2,signmethod=hmacsha256|"
    sign = compute_aliyun_sign(device.mqtt_device_secret, f"{pk}.{dn}", dn, pk, ts, "hmacsha256")
    client = MQTTClient(client_id=client_id, config={"auto_reconnect": False})
    await client.connect(f"mqtt://{dn}%26{pk}:{sign}@127.0.0.1:{port}/")
    return client


async def _plain_client(port, client_id="petkit-local-bridge"):
    client = MQTTClient(client_id=client_id, config={"auto_reconnect": False})
    await client.connect(f"mqtt://127.0.0.1:{port}/")
    return client


async def _received(client, timeout=0.6):
    try:
        msg = await client.deliver_message(timeout_duration=timeout)
    except asyncio.TimeoutError:
        return None
    return msg.topic if msg else None


@pytest.fixture
async def broker():
    reg, devices = _registry()
    port = _free_port()
    b = await start_broker(port, reg, strict_auth=True, acl=True)
    clients = []
    try:
        yield port, devices, clients
    finally:
        for c in clients:
            try:
                await c.disconnect()
            except Exception:
                pass
        await b.shutdown()


async def test_a_device_reaches_its_own_topics_and_no_one_elses(broker):
    port, (box, feeder), clients = broker
    pk, dn = box.mqtt_product_key, box.mqtt_device_name
    dev = await _device_client(port, box)
    clients.append(dev)

    codes = await dev.subscribe([
        (f"/sys/{pk}/{dn}/thing/service/#", QOS_0),          # its own commands
        ("#", QOS_0),                                         # everything
        ("/sys/+/+/thing/event/+/post", QOS_0),               # everyone's telemetry
        (f"/sys/{feeder.mqtt_product_key}/feeder/thing/service/#", QOS_0),  # another device
    ])
    assert codes[0] != SUBACK_REFUSED
    assert codes[1:] == [SUBACK_REFUSED] * 3


async def test_our_bridge_still_sees_everything_and_commands_still_arrive(broker):
    """The bridge is the whole application: it must keep its `+` subscriptions
    and its ability to publish a command to any device."""
    port, (box, _), clients = broker
    pk, dn = box.mqtt_product_key, box.mqtt_device_name
    bridge = await _plain_client(port)
    dev = await _device_client(port, box)
    clients += [bridge, dev]
    assert await bridge.subscribe([("/sys/+/+/thing/event/+/post", QOS_0)]) == [QOS_0]

    await dev.publish(f"/sys/{pk}/{dn}/thing/event/property/post", b"{}", qos=QOS_0)
    assert await _received(bridge) == f"/sys/{pk}/{dn}/thing/event/property/post"

    # The device was subscribed to its command space on its behalf at CONNECT.
    await bridge.publish(f"/sys/{pk}/{dn}/thing/service/property/set", b"{}", qos=QOS_0)
    assert await _received(dev) == f"/sys/{pk}/{dn}/thing/service/property/set"


async def test_a_device_cannot_command_another_device(broker):
    port, (box, feeder), clients = broker
    victim = await _device_client(port, feeder)
    attacker = await _device_client(port, box)
    clients += [victim, attacker]
    topic = f"/sys/{feeder.mqtt_product_key}/feeder/thing/service/property/set"
    await attacker.publish(topic, b'{"method":"thing.service.property.set"}', qos=QOS_0)
    assert await _received(victim) is None


def test_a_client_without_a_device_identity_must_be_this_host():
    plugin = AliyunAuthPlugin.__new__(AliyunAuthPlugin)
    plugin._registry, plugin._strict, plugin._acl, plugin._hub = DeviceRegistry(), True, True, None

    def session(addr):
        return SimpleNamespace(client_id="laptop", username="", password="", remote_address=addr)

    assert asyncio.run(plugin.authenticate(session=session("127.0.0.1"))) is True
    assert asyncio.run(plugin.authenticate(session=session("::1"))) is True
    assert asyncio.run(plugin.authenticate(session=session("192.168.1.50"))) is False
    assert asyncio.run(plugin.authenticate(session=session(None))) is False

    plugin._acl = False  # today's behaviour, unchanged
    assert asyncio.run(plugin.authenticate(session=session("192.168.1.50"))) is True


def test_which_topics_belong_to_a_device():
    for own in ("/sys/pk/dn/thing/event/property/post", "/sys/pk/dn/thing/service/#",
                "/sys/pk/dn/thing/event/+/post_reply", "/pk/dn/user/get",
                "/ota/device/inform/pk/dn"):
        assert device_may_use(own, "pk", "dn"), own
    for other in ("#", "/sys/+/+/thing/event/+/post", "/sys/pk/+/thing/service/#",
                  "/sys/pk/other/thing/service/set", "/sys/other/dn/x", "/broadcast/pk/x",
                  "/sys/pk/d"):
        assert not device_may_use(other, "pk", "dn"), other
    assert not device_may_use("/sys/pk/dn/x", "", "")


def test_loopback_detection():
    for addr in ("127.0.0.1", "127.8.9.10", "::1", "::ffff:127.0.0.1", "localhost"):
        assert is_loopback(addr), addr
    for addr in ("192.168.1.228", "172.17.0.1", "10.0.0.2", "", None, "nonsense"):
        assert not is_loopback(addr), addr


async def test_without_the_acl_nothing_changes():
    reg, (box, _) = _registry()
    port = _free_port()
    b = await start_broker(port, reg)
    client = await _plain_client(port, "laptop")
    try:
        assert await client.subscribe([("#", QOS_0)]) == [QOS_0]
    finally:
        await client.disconnect()
        await b.shutdown()
