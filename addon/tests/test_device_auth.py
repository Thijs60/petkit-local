"""Observing how devices sign their HTTP requests (http/device_auth.py).

Nothing here may refuse a request — observing is the whole point until a real
device has been watched — so every integration test also checks the device
still got its answer.
"""
import time

from aiohttp.test_utils import TestClient, TestServer

from petkit_local.devices.registry import DeviceRegistry
from petkit_local.http import device_auth as da
from petkit_local.http.cloud_fetch import signature, x_device_header
from petkit_local.http.middleware.device import parse_x_device
from petkit_local.http.server import create_app
from petkit_local.web.hub import EventHub
from petkit_local.web.panel import create_panel_app

CONFIG = {"api_url": "http://192.168.1.228/6/", "capture": False,
          "capture_dir": "/nonexistent", "data_dir": "/nonexistent"}


def _device(reg=None, wire_type="T5"):
    reg = reg or DeviceRegistry()
    d = reg.get_or_create(petkit_id=30005690, device_type="t5", serial_number="SN1")
    d.wire_type = wire_type
    return reg, d


def test_a_header_the_firmware_would_send_is_valid():
    _, d = _device()
    info = parse_x_device(x_device_header(d))
    assert da.verdict(info, d) == da.VALID
    # The T5 writes hex digests in uppercase elsewhere; case is not meaning.
    info["sign"] = info["sign"].upper()
    assert da.verdict(info, d) == da.VALID


def test_anything_else_is_named_for_what_it_is():
    _, d = _device()
    good = parse_x_device(x_device_header(d))
    assert da.verdict(dict(good, sign="0" * 32), d) == da.INVALID
    assert da.verdict(dict(good, nonce="other"), d) == da.INVALID
    # `type` is hashed as sent: signing T5 and claiming t5 is a different request.
    assert da.verdict(dict(good, type="t5"), d) == da.INVALID
    assert da.verdict({k: v for k, v in good.items() if k != "sign"}, d) == da.UNSIGNED
    assert da.verdict(None, d) == da.UNSIGNED
    assert da.verdict(good, None) == da.UNKNOWN_DEVICE


def test_it_is_the_secret_we_handed_out_that_counts():
    _, d = _device()
    ts = int(time.time())
    theirs = signature(d.petkit_id, "n1", ts, "T5", "a-secret-from-petkits-cloud")
    info = {"id": str(d.petkit_id), "nonce": "n1", "timestamp": str(ts), "type": "T5", "sign": theirs}
    assert da.verdict(info, d) == da.INVALID
    info["sign"] = signature(d.petkit_id, "n1", ts, "T5", d.signing_secret)
    assert da.verdict(info, d) == da.VALID


def test_the_ledger_counts_each_endpoint_and_verdict_once_per_row():
    now = [1000.0]
    ledger = da.SignatureLedger(clock=lambda: now[0])
    assert ledger.note("dev_device_info", da.VALID, {"timestamp": "990"}, 1) is True
    now[0] = 1005.0
    assert ledger.note("dev_device_info", da.VALID, {"timestamp": "1005"}, 1) is False
    assert ledger.note("dev_signup", da.UNSIGNED, None, None) is True
    rows = {(r["endpoint"], r["verdict"]): r for r in ledger.snapshot()}
    assert rows[("dev_device_info", "valid")]["count"] == 2
    assert rows[("dev_device_info", "valid")]["max_skew_s"] == 10
    assert rows[("dev_signup", "unsigned")]["device_ids"] == []


def test_the_ledger_cannot_be_grown_without_bound():
    ledger = da.SignatureLedger()
    for i in range(da._MAX_ROWS + 50):
        ledger.note(f"made-up-{i}", da.UNSIGNED, None, None)
    assert len(ledger.snapshot()) == da._MAX_ROWS


async def test_every_request_is_judged_and_still_answered():
    reg, d = _device()
    app = create_app(reg, dict(CONFIG))
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        signed = await client.get("/6/t5/dev_device_info",
                                  headers={"X-Device": x_device_header(d)})
        forged = await client.get("/6/t5/dev_device_info",
                                  headers={"X-Device": f"id={d.petkit_id}&nonce=x&timestamp=1"
                                                       f"&type=T5&sign={'0' * 32}"})
        bare = await client.get("/6/t5/dev_device_info", params={"id": d.petkit_id})
        # Observing only: every one of them still gets its answer.
        assert (signed.status, forged.status, bare.status) == (200, 200, 200)
        rows = {(r["endpoint"], r["verdict"]): r["count"] for r in app[da.LEDGER_KEY].snapshot()}
        assert rows == {("dev_device_info", "valid"): 1, ("dev_device_info", "invalid"): 1,
                        ("dev_device_info", "unsigned"): 1}
    finally:
        await client.close()


async def _device_info(client, d, header):
    headers = {"X-Device": header} if header else {}
    params = {} if header else {"id": d.petkit_id}
    return await (await client.get("/6/t5/dev_device_info", headers=headers,
                                   params=params)).json()


async def test_once_a_device_signs_an_unsigned_ask_gets_no_secrets():
    reg, d = _device()
    app = create_app(reg, dict(CONFIG))
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        # Before the device has ever signed: today's behaviour, secret included.
        assert "secret" in (await _device_info(client, d, None))["result"]
        assert d.signs_requests is False

        signed = await _device_info(client, d, x_device_header(d))
        assert signed["result"]["secret"] == d.signing_secret
        assert d.signs_requests is True

        # From now on an unsigned or forged ask is not the device.
        bare = await _device_info(client, d, None)
        forged = await _device_info(client, d, f"id={d.petkit_id}&nonce=x&timestamp=1"
                                               f"&type=T5&sign={'0' * 32}")
        for answer in (bare, forged):
            assert "secret" not in answer["result"]
            # Same answer otherwise: no error for the firmware to retry on.
            assert answer["result"]["id"] == d.petkit_id
        # The device itself still gets everything.
        again = await _device_info(client, d, x_device_header(d))
        assert again["result"]["secret"] == d.signing_secret
    finally:
        await client.close()


def _keys(sts):
    return {c.get("primaryAesKeyStr") for c in sts["result"]["capability"]}


async def test_the_media_key_goes_only_to_the_device_itself(tmp_path):
    """Measured on a T6: dev_oss_sts_info_new_v2 is always validly signed. The
    key decrypts every upload, so an unsigned ask in a signing device's name,
    or one naming no device at all, does not get it."""
    reg, d = _device()
    app = create_app(reg, dict(CONFIG, data_dir=str(tmp_path),
                               bucket_endpoint="https://192.168.1.228:9001"))
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        path = "/6/t5/dev_oss_sts_info_new_v2"
        signed = await (await client.post(path, headers={"X-Device": x_device_header(d)})).json()
        (real,) = _keys(signed)
        assert real and real != "0" * 16

        bare = await (await client.post(path, params={"id": d.petkit_id})).json()
        assert _keys(bare) == {None}
        assert bare["result"]["capability"], "the rest of the answer stays"

        stranger = await (await client.post(path, headers={"X-Device": "type=T5"})).json()
        assert real not in _keys(stranger)
        assert real not in str(stranger)
    finally:
        await client.close()


def test_strip_secrets_reaches_nested_credentials():
    payload = {"result": {"secret": "s", "id": 1,
                          "settings": {"k3Config": {"secret": "k3"}},
                          "list": [{"deviceSecret": "m", "name": "x"}],
                          "primaryAesKeyStr": "a", "standbyAesKeyStr": "b"}}
    assert da.strip_secrets(payload) == {
        "result": {"id": 1, "settings": {"k3Config": {}}, "list": [{"name": "x"}]}}


def test_signing_is_remembered_across_a_restart():
    reg, d = _device()
    d.signs_requests = True
    from petkit_local.devices.base import Device
    assert Device.from_dict(d.to_dict()).signs_requests is True
    assert Device.from_dict({"device_type": "t5", "petkit_id": 1}).signs_requests is False


async def test_the_panel_shows_the_tally():
    ledger = da.SignatureLedger()
    ledger.note("dev_signup", da.VALID, None, 7)
    panel = create_panel_app(DeviceRegistry(), None, EventHub(), {"data_dir": "/nonexistent"})
    panel["signature_ledger"] = ledger
    client = TestClient(TestServer(panel))
    await client.start_server()
    try:
        body = await (await client.get("/api/device-signatures")).json()
        assert [(r["endpoint"], r["verdict"], r["device_ids"]) for r in body["rows"]] == [
            ("dev_signup", "valid", [7])]
    finally:
        await client.close()
