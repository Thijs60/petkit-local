"""dev_package_auth — the T6 waste-bag cartridge approval (`http/handlers/package.py`)."""
import tempfile

from aiohttp.test_utils import TestClient, TestServer

from petkit_local.devices.registry import DeviceRegistry
from petkit_local.http.handlers import package
from petkit_local.http.server import create_app

CONFIG = {
    "api_url": "http://192.0.2.50:8080/6/",
    "mqtt_port": 1883,
    "proxy_mode": False,
    "proxy_upstream": "",
    "proxy_block_run_cmd": True,
    "data_dir": "",
}

HDR = {"X-Device": "id=100&sn=SN100"}
SN = "20260319BA122094"
QUERY = {"sn": SN, "secret": "hBjmODwcAW4uriWu"}


async def _client(tmp):
    reg = DeviceRegistry()
    device = reg.get_or_create(petkit_id=100, device_type="t6", serial_number="SN100")
    config = dict(CONFIG)
    config["data_dir"] = tmp
    client = TestClient(TestServer(create_app(reg, config)))
    await client.start_server()
    return client, device


async def _ask(client, query=QUERY, headers=HDR):
    r = await client.get("/6/t6/dev_package_auth", params=query, headers=headers)
    assert r.status == 200
    return (await r.json())["result"]


async def test_a_new_cartridge_is_approved_in_petkits_shape(monkeypatch):
    """The captured PetKit body: install time = the first request, count 0."""
    monkeypatch.setattr(package.time, "time", lambda: 1797500313.4)
    with tempfile.TemporaryDirectory() as tmp:
        client, device = await _client(tmp)
        try:
            assert await _ask(client) == {"packageInstallTime": 1797500313, "count": 0}
        finally:
            await client.close()


async def test_the_install_time_stays_put_when_the_box_asks_again(monkeypatch):
    """A T6 re-asks after loading the bag; it got PetKit's ORIGINAL time back."""
    clock = [1797500313.0]
    monkeypatch.setattr(package.time, "time", lambda: clock[0])
    with tempfile.TemporaryDirectory() as tmp:
        client, device = await _client(tmp)
        try:
            first = await _ask(client)
            clock[0] += 1238
            again = await _ask(client)
            assert again["packageInstallTime"] == first["packageInstallTime"] == 1797500313
        finally:
            await client.close()


async def test_the_count_follows_the_box_for_the_current_cartridge():
    """A re-ask after a reboot must not tell the box to forget bags it used."""
    with tempfile.TemporaryDirectory() as tmp:
        client, device = await _client(tmp)
        try:
            await _ask(client)
            device.state["packageCount"] = 4
            assert (await _ask(client))["count"] == 4
            device.state["packageCount"] = 0      # a value read before it caught up
            assert (await _ask(client))["count"] == 4
        finally:
            await client.close()


async def test_a_different_cartridge_starts_at_zero():
    """The box's count belongs to the cartridge it USED; a new one has none."""
    with tempfile.TemporaryDirectory() as tmp:
        client, device = await _client(tmp)
        try:
            await _ask(client)
            device.state["packageCount"] = 11
            other = await _ask(client, {"sn": "20260319BA121854", "secret": "x"})
            assert other["count"] == 0
            assert device.config[package.CURRENT_KEY] == "20260319BA121854"
        finally:
            await client.close()


async def test_the_secret_is_never_stored():
    with tempfile.TemporaryDirectory() as tmp:
        client, device = await _client(tmp)
        try:
            await _ask(client)
            assert "hBjmODwcAW4uriWu" not in repr(device.config)
            assert set(device.config[package.PACKAGES_KEY][SN]) == {"installed", "count"}
        finally:
            await client.close()


async def test_no_serial_or_unknown_device_gets_the_old_empty_answer():
    with tempfile.TemporaryDirectory() as tmp:
        client, device = await _client(tmp)
        try:
            assert await _ask(client, {"secret": "x"}) == {}
            assert await _ask(client, {"sn": "A" * 200}) == {}
            assert await _ask(client, headers={"X-Device": "id=999&sn=NOPE"}) == {}
            assert package.PACKAGES_KEY not in device.config
        finally:
            await client.close()


async def test_only_the_newest_cartridges_are_remembered():
    with tempfile.TemporaryDirectory() as tmp:
        client, device = await _client(tmp)
        try:
            for i in range(package.MAX_REMEMBERED + 3):
                await _ask(client, {"sn": f"SN{i:04d}", "secret": "x"})
            kept = device.config[package.PACKAGES_KEY]
            assert len(kept) == package.MAX_REMEMBERED
            assert "SN0000" not in kept
            assert f"SN{package.MAX_REMEMBERED + 2:04d}" in kept
        finally:
            await client.close()


async def test_a_cartridge_petkit_approved_keeps_the_boxs_time_and_count(monkeypatch):
    """Approved by PetKit before this handler: the box re-asks after a bag load
    and must hear ITS install time and count, not "now" and 0."""
    monkeypatch.setattr(package.time, "time", lambda: 1797505000.0)
    with tempfile.TemporaryDirectory() as tmp:
        client, device = await _client(tmp)
        try:
            device.state.update({"packageSn": SN, "packageInstall": 1797500313,
                                 "packageCount": 3})
            assert await _ask(client) == {"packageInstallTime": 1797500313, "count": 3}
        finally:
            await client.close()


async def test_a_swapped_in_cartridge_does_not_inherit_the_old_ones_time(monkeypatch):
    """Mid-swap the box still reports the OLD cartridge; the new serial must not
    pick up its time or count."""
    monkeypatch.setattr(package.time, "time", lambda: 1797505000.0)
    with tempfile.TemporaryDirectory() as tmp:
        client, device = await _client(tmp)
        try:
            device.state.update({"packageSn": "20260319BA121854",
                                 "packageInstall": 1795120001, "packageCount": 11})
            assert await _ask(client) == {"packageInstallTime": 1797505000, "count": 0}
        finally:
            await client.close()
