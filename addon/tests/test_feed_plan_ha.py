"""The feeding plan in Home Assistant: pick a feed, skip it, add a one-off.

The same one-day changes as the panel's "Upcoming feeds" (`test_feed_skip.py`),
through HA's entities — and the one thing HA needs that the panel does not: a
select whose options are the coming week's feeds is re-announced whenever they
change, because HA reads a select's options only from its discovery config.
"""
import json
import time

import pytest

from petkit_local.devices.base import Device, Refused
from petkit_local.devices.registry import DeviceRegistry
from petkit_local.ha import feed_plan
from petkit_local.ha.categories import get_entities_for_device
from petkit_local.ha.commands import handle_ha_command
from petkit_local.ha.publisher import HAPublisher
from tests._fakes import FakeMqttClient

#: 06:00 local on Thursday 2026-12-17 — before both of the day's meals.
NOW = time.mktime((2026, 12, 17, 6, 0, 0, 0, 0, -1))


@pytest.fixture(autouse=True)
def _frozen(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)


def _feeder() -> Device:
    d = Device(device_type="d4sh", petkit_id=7, serial_number="F")
    d.config["feed_schedule"] = {"schedule": [{"re": "1,2,3,4,5,6,7", "it": [
        {"id": "n_32400", "t": 32400, "a1": 1, "a2": 1},
        {"id": "n_48600", "t": 48600, "a1": 1, "a2": 1},
    ]}], "v": 2}
    return d


def _entity(key):
    return next(e for e in get_entities_for_device(_feeder()) if e.key == key)


def _press(device, key):
    return handle_ha_command(device, _entity(key), key)


def _latest_ids(command):
    _suffix, envelope = command
    return [e["id"] for e in json.loads(envelope["params"]["feed"])["latest"]]


def test_the_plan_names_the_week_and_starts_on_the_next_feed():
    plan = feed_plan.feed_plan_state(_feeder())
    assert plan["choices"]["options"][:3] == [
        "Thu 17 Dec 09:00", "Thu 17 Dec 13:30", "Fri 18 Dec 09:00"]
    assert plan["choices"]["values"][0] == "s_20261217_32400"
    assert len(plan["choices"]["options"]) == 14
    assert plan["choice"] == "s_20261217_32400"
    assert plan["next"].startswith("2026-12-17T09:00:00")
    assert plan["upcoming"]["feeds"][0] == {
        "time": plan["next"], "kind": "meal", "hopper_1": 1, "hopper_2": 1,
        "skipped": False}


def test_skipping_the_chosen_meal_from_ha():
    d = _feeder()
    assert handle_ha_command(d, _entity("upcoming_feed"), "Thu 17 Dec 13:30") is None
    command = _press(d, "skip_feed")
    assert "s_20261217_32400" in _latest_ids(command)
    assert "s_20261217_48600" not in _latest_ids(command)

    plan = feed_plan.feed_plan_state(d)
    assert "Thu 17 Dec 13:30 (skipped)" in plan["choices"]["options"]
    assert plan["choice"] == "s_20261217_48600"  # the pick survives its relabel
    # The next feed that will really happen is unaffected by a later skip.
    assert plan["next"].startswith("2026-12-17T09:00:00")

    assert "s_20261217_48600" in _latest_ids(_press(d, "restore_feed"))
    assert "skipped" not in d.config["feed_schedule"]


def test_skipping_the_next_meal_moves_next_feed_on():
    d = _feeder()
    _press(d, "skip_feed")  # nothing picked: the select starts on the next feed
    assert feed_plan.feed_plan_state(d)["next"].startswith("2026-12-17T13:30:00")


def test_an_unknown_label_is_refused_and_stores_nothing():
    d = _feeder()
    with pytest.raises(Refused):
        handle_ha_command(d, _entity("upcoming_feed"), "Mon 1 Jan 09:00")
    assert "feedChoice" not in (d.config.get("local") or {})


def test_a_one_off_goes_at_the_next_time_its_clock_time_comes_round():
    d = _feeder()
    d.config["local"] = {"feedAmount1": 2, "feedAmount2": 0}
    assert handle_ha_command(d, _entity("one_off_feed_time"), "05:30:00") is None
    assert d.config["local"]["oneOffTime"] == 19800

    command = _press(d, "add_one_off_feed")
    # 05:30 has passed at 06:00, so it is tomorrow's 05:30.
    assert "d_20261218_19800" in _latest_ids(command)
    entry = d.config["feed_schedule"]["deferred"][0]
    assert (entry["a1"], entry["a2"]) == (2, 0)
    # The select moves to the new one-off, so Skip Feed cancels it straight away.
    assert feed_plan.feed_plan_state(d)["choice"] == "d_20261218_19800"
    assert "Fri 18 Dec 05:30 (one-off)" in feed_plan.feed_plan_state(d)["choices"]["options"]

    assert "d_20261218_19800" not in _latest_ids(_press(d, "skip_feed"))
    assert d.config["feed_schedule"]["deferred"] == []


def test_a_one_off_needs_a_time_and_a_portion():
    d = _feeder()
    with pytest.raises(Refused):
        _press(d, "add_one_off_feed")
    handle_ha_command(d, _entity("one_off_feed_time"), "12:00:00")
    d.config["local"].update(feedAmount1=0, feedAmount2=0)
    with pytest.raises(Refused):
        _press(d, "add_one_off_feed")
    assert not d.config["feed_schedule"].get("deferred")


def test_restore_is_refused_for_a_one_off():
    d = _feeder()
    handle_ha_command(d, _entity("one_off_feed_time"), "12:00:00")
    _press(d, "add_one_off_feed")
    with pytest.raises(Refused):
        _press(d, "restore_feed")


def test_a_feeder_with_no_schedule_offers_one_placeholder_option():
    d = Device(device_type="d4sh", petkit_id=7, serial_number="F")
    plan = feed_plan.feed_plan_state(d)
    assert plan["choices"] == {"options": ["No feeds coming up"], "values": [""]}
    assert plan["next"] is None
    with pytest.raises(Refused):
        _press(d, "skip_feed")


# --- the publisher ---------------------------------------------------------

def _select_configs(client):
    return [json.loads(p) for t, p, _ in client.published
            if t.endswith("_upcoming_feed/config") and p]


async def test_the_select_is_reannounced_when_its_feeds_change():
    reg = DeviceRegistry()
    d = reg.get_or_create(petkit_id=7, device_type="d4sh", serial_number="F")
    d.config["feed_schedule"] = _feeder().config["feed_schedule"]
    pub = HAPublisher(reg, {})
    pub._client = FakeMqttClient()
    pub._connected = True

    await pub.publish_discovery(d)
    first = _select_configs(pub._client)
    assert first[-1]["options"][0] == "Thu 17 Dec 09:00"

    # Nothing changed: the state goes out, the config does not again.
    pub._client.published.clear()
    await pub.publish_state(d)
    assert not _select_configs(pub._client)

    # A skip relabels an option: the config goes out BEFORE the state.
    feed_plan.choose(d, "Thu 17 Dec 09:00")
    feed_plan.skip_chosen(d)
    pub._client.published.clear()
    await pub.publish_state(d)
    topics = [t for t, _p, _ in pub._client.published]
    config_at = next(i for i, t in enumerate(topics) if t.endswith("_upcoming_feed/config"))
    assert config_at < topics.index("petkit-local/7/state")
    assert _select_configs(pub._client)[-1]["options"][0] == "Thu 17 Dec 09:00 (skipped)"

    # And the command index routes labels from the new list.
    entity = pub._commands._entity_index[7]["upcoming_feed"]
    assert entity.options[0] == "Thu 17 Dec 09:00 (skipped)"
