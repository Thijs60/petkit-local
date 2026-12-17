"""Changing one day of a feeder's plan without touching its schedule.

A meal is skipped by leaving that day's instance (`s_YYYYMMDD_SSSSS`) out of
`latest[]`; a one-off is a `d_` entry in it. Both reach a feeder on MQTT as the
cloud's own `property.set{feed}` push — a feeder there no longer polls the
heartbeat, so a change that only queued `feed_get:1` sat unseen until it
reconnected.
"""
import json
import time

from aiohttp.test_utils import TestClient, TestServer

from petkit_local.devices.ble import BLERegistry
from petkit_local.devices.registry import DeviceRegistry
from petkit_local.http.handlers import feed as feed_mod
from petkit_local.web.hub import EventHub
from petkit_local.web.panel import create_panel_app

#: 06:00 local on 2026-12-17, a Thursday — before both of the day's meals.
NOW = time.mktime((2026, 12, 17, 6, 0, 0, 0, 0, -1))
BREAKFAST, LUNCH = 32400, 48600  # 09:00, 13:30


def _feed():
    return {"schedule": [{"re": "1,2,3,4,5,6,7", "it": [
        {"id": "n_32400", "t": BREAKFAST, "a1": 1, "a2": 1},
        {"id": "n_48600", "t": LUNCH, "a1": 1, "a2": 1},
    ]}], "v": 2}


def _ids(latest):
    return [e["id"] for e in latest]


def test_a_skipped_meal_leaves_latest_but_not_the_schedule():
    feed = _feed()
    assert feed_mod.set_meal_skipped(feed, "s_20261217_32400", True, NOW)
    latest = feed_mod._build_latest(feed, NOW)
    assert "s_20261217_32400" not in _ids(latest)
    # The same meal tomorrow, and today's other meal, are untouched.
    assert {"s_20261217_48600", "s_20261218_32400", "s_20261218_48600"} <= set(_ids(latest))
    assert feed["schedule"] == _feed()["schedule"]


def test_a_restored_meal_comes_back():
    feed = _feed()
    feed_mod.set_meal_skipped(feed, "s_20261217_32400", True, NOW)
    assert feed_mod.set_meal_skipped(feed, "s_20261217_32400", False, NOW)
    assert "s_20261217_32400" in _ids(feed_mod._build_latest(feed, NOW))
    assert "skipped" not in feed


def test_only_a_meal_still_to_come_can_be_skipped():
    feed = _feed()
    # 09:00 has passed at 10:00; Friday's 10:00 was never a meal; a week out is
    # beyond what can be listed.
    later = NOW + 4 * 3600
    assert not feed_mod.set_meal_skipped(feed, "s_20261217_32400", True, later)
    assert not feed_mod.set_meal_skipped(feed, "s_20261218_36000", True, NOW)
    assert not feed_mod.set_meal_skipped(feed, "s_20261230_32400", True, NOW)
    assert "skipped" not in feed


def test_a_skip_a_week_out_waits_until_its_day_reaches_latest():
    feed = _feed()
    assert feed_mod.set_meal_skipped(feed, "s_20261222_48600", True, NOW)
    four_days_on = NOW + 4 * 86400 + 3 * 3600  # Mon 12-21, 09:00 local
    assert "s_20261222_48600" not in _ids(feed_mod._build_latest(feed, four_days_on))
    assert "s_20261222_32400" in _ids(feed_mod._build_latest(feed, four_days_on))


def test_past_skips_are_pruned():
    feed = _feed()
    feed_mod.set_meal_skipped(feed, "s_20261217_32400", True, NOW)
    feed_mod.set_meal_skipped(feed, "s_20261218_32400", True, NOW)
    feed_mod._build_latest(feed, NOW + 86400)  # Friday 06:00
    assert feed["skipped"] == ["s_20261218_32400"]


def test_upcoming_lists_a_week_of_meals_and_the_one_offs():
    feed = _feed()
    feed["deferred"] = [{"id": "d_20261219_64800", "a1": 2, "a2": 0,
                         "fire_at": NOW + 2 * 86400 + 12 * 3600}]
    feed_mod.set_meal_skipped(feed, "s_20261218_48600", True, NOW)
    up = feed_mod.upcoming_feeds(feed, NOW)
    meals = [f for f in up if f["kind"] == "meal"]
    assert len(meals) == 14  # two a day, seven days, today's both still ahead
    assert [f["id"] for f in up if f["skipped"]] == ["s_20261218_48600"]
    once = [f for f in up if f["kind"] == "once"]
    assert once == [{"id": "d_20261219_64800", "fire_at": NOW + 2 * 86400 + 12 * 3600,
                     "a1": 2, "a2": 0, "kind": "once", "skipped": False}]
    assert [f["fire_at"] for f in up] == sorted(f["fire_at"] for f in up)


# --- the panel ---------------------------------------------------------------

class FakeBridge:
    _client = object()

    def __init__(self):
        self.sent = []

    async def publish_to_device(self, device, suffix, payload):
        self.sent.append((device.petkit_id, suffix, payload))


def _panel():
    reg = DeviceRegistry()
    reg.get_or_create(petkit_id=1, device_type="d4sh", serial_number="SN")
    reg.get(1).mqtt_connected = True
    reg.get(1).config["feed_schedule"] = _feed()
    bridge = FakeBridge()
    app = create_panel_app(reg, BLERegistry(), EventHub(),
                           {"api_url": "http://x/6/", "mqtt_tls": True,
                            "mqtt_tls_port": 443, "capture": False,
                            "capture_dir": "/nope"},
                           bridge)
    return app, reg, bridge


async def _client(app):
    c = TestClient(TestServer(app))
    await c.start_server()
    return c


def _pushed_latest(bridge):
    _did, suffix, envelope = bridge.sent[-1]
    assert suffix == "property/set"
    return _ids(json.loads(envelope["params"]["feed"])["latest"])


async def test_skipping_from_the_panel_pushes_the_plan_without_that_meal():
    app, reg, bridge = _panel()
    c = await _client(app)
    try:
        feeds = (await (await c.get("/api/devices/1/upcoming-feeds")).json())["feeds"]
        first = feeds[0]["id"]  # a daily meal: always within the next day
        r = await c.post("/api/devices/1/upcoming-feeds",
                         data=json.dumps({"id": first, "skip": True}))
        assert r.status == 200 and (await r.json())["delivered"] == "mqtt"
        assert first not in _pushed_latest(bridge)
        assert reg.get(1).config["feed_schedule"]["skipped"] == [first]

        r = await c.post("/api/devices/1/upcoming-feeds",
                         data=json.dumps({"id": first, "skip": False}))
        assert r.status == 200
        assert first in _pushed_latest(bridge)
    finally:
        await c.close()


async def test_skipping_something_that_is_not_a_coming_meal_is_refused():
    app, reg, bridge = _panel()
    c = await _client(app)
    try:
        for body in ({"id": "s_19990101_32400", "skip": True}, {"id": "d_x"}, {}):
            r = await c.post("/api/devices/1/upcoming-feeds", data=json.dumps(body))
            assert r.status == 400
        assert not bridge.sent
        assert "skipped" not in reg.get(1).config["feed_schedule"]
    finally:
        await c.close()


async def test_a_one_off_reaches_a_feeder_on_mqtt_at_once():
    """The bug this fixes: adding a one-off only queued the heartbeat's
    `feed_get:1`, which a feeder on MQTT never polls."""
    app, reg, bridge = _panel()
    c = await _client(app)
    try:
        soon = time.localtime(time.time() + 2 * 3600)
        body = {"date": time.strftime("%Y-%m-%d", soon),
                "time": time.strftime("%H:%M", soon), "a1": 1, "a2": 0}
        r = await c.post("/api/devices/1/deferred-feed", data=json.dumps(body))
        assert r.status == 200 and (await r.json())["delivered"] == "mqtt"
        fid = reg.get(1).config["feed_schedule"]["deferred"][0]["id"]
        assert fid in _pushed_latest(bridge)

        r = await c.post("/api/devices/1/deferred-feed", data=json.dumps(body))
        assert r.status == 400  # the same minute twice would be one id twice

        r = await c.delete(f"/api/devices/1/deferred-feed/{fid}")
        assert r.status == 200
        assert fid not in _pushed_latest(bridge)
    finally:
        await c.close()


async def test_saving_the_schedule_keeps_the_skips_and_one_offs():
    app, reg, bridge = _panel()
    stored = reg.get(1).config["feed_schedule"]
    stored["skipped"] = ["s_20991231_32400"]
    stored["deferred"] = [{"id": "d_20991231_64800", "a1": 1, "a2": 0,
                           "fire_at": 4102444800}]
    c = await _client(app)
    try:
        # What the editor sends back: the meals, and a stale copy of the rest.
        value = {**_feed(), "deferred": []}
        r = await c.post("/api/devices/1/schedule",
                         data=json.dumps({"target": "feed_schedule", "value": value}))
        assert r.status == 200
        saved = reg.get(1).config["feed_schedule"]
        assert saved["skipped"] == ["s_20991231_32400"]
        assert saved["deferred"][0]["id"] == "d_20991231_64800"
    finally:
        await c.close()
