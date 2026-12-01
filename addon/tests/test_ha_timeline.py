"""The Timeline sensor: the panel's Timeline cards, for every HA user.

The panel is for HA admins only, so the same cards reach Home Assistant as a
sensor whose attributes a dashboard card loops over. It reads its own topic,
is rebuilt from the event store, and must stay under HA's 16 KiB attribute
limit or the recorder drops it with a warning on every change.
"""
import json
import os

from petkit_local.devices.registry import DeviceRegistry
from petkit_local.ha.categories import get_entities_for_device
from petkit_local.ha.discovery import build_discovery_payload
from petkit_local.ha.entities.events import TIMELINE_ENTITIES
from petkit_local.ha.publisher import HAPublisher
from petkit_local.ha.timeline import build_timeline, session_entry
from tests._fakes import FakeMqttClient

T0 = 1_780_000_000.0
DEV = 30005690
ROOT = os.path.join(os.sep, "media", "petkit")


def _visit_session(**kw):
    s = {"kind": "visit", "id": 1, "event_kind": "toilet_visit", "event_type": "10",
         "ts": T0 + 90, "display_ts": T0, "pet_id": None, "attribution": None,
         "duration_sec": 84.6, "weight": 4620, "content": {}, "state": {}, "media": []}
    s.update(kw)
    return s


def test_a_visit_reads_like_the_panel_card():
    pets = {7: {"id": 7, "name": "Poppy"}}
    e = session_entry(_visit_session(pet_id=7, attribution="weight"), pets, "t6", ROOT)
    assert e["ts"] == T0  # when the cat went in, not when the report landed
    assert e["title"] == "spent 85s · weighed 4.62 kg"
    assert (e["tag"], e["icon"]) == ("Toilet", "mdi:cat")
    assert (e["pet"], e["by"]) == ("Poppy", "weight")


def test_a_visit_with_no_facts_still_says_what_it_was():
    e = session_entry(_visit_session(duration_sec=None, weight=None), {}, "t6", ROOT)
    assert e["title"] == "toilet visit"
    assert (e["pet"], e["by"]) == (None, None)


def test_a_deleted_pet_names_nobody():
    """A pet can be deleted while its visits remain."""
    e = session_entry(_visit_session(pet_id=99, attribution="face"), {}, "t6", ROOT)
    assert (e["pet"], e["by"]) == (None, None)


def test_media_is_offered_relative_to_the_media_root():
    still = os.path.join(ROOT, "T6", "Snapshots", "2026-12-01", "10-00-00 Toilet visit.jpg")
    clip = os.path.join(ROOT, "T6", "Clips", "2026-12-01", "10-00-00 Toilet visit.mp4")
    media = [
        {"category": "dynamicVideo", "status": "ready", "media_path": clip},
        {"category": "eventImage", "status": "pending", "media_path": None},
        {"category": "wasteCheck", "status": "ready", "media_path": still},
    ]
    e = session_entry(_visit_session(media=media), {}, "t6", ROOT)
    assert e["snapshot"] == "T6/Snapshots/2026-12-01/10-00-00 Toilet visit.jpg"
    assert e["clip"] == "T6/Clips/2026-12-01/10-00-00 Toilet visit.mp4"


def test_a_file_outside_the_media_root_is_not_offered():
    outside = os.path.join(os.sep, "data", "x.jpg")
    media = [{"category": "eventImage", "status": "ready", "media_path": outside}]
    assert session_entry(_visit_session(media=media), {}, "t6", ROOT)["snapshot"] is None


def test_the_state_is_the_newest_card_and_the_list_is_capped():
    sessions = [_visit_session(id=i, display_ts=T0 - i * 60) for i in range(30)]
    doc = build_timeline(sessions, {}, "t6", ROOT, max_sessions=5)
    assert len(doc["attributes"]["sessions"]) == 5
    assert doc["latest"].startswith("2026-05-28T")  # ISO with a zone, for a timestamp sensor
    assert doc["latest"].endswith("+00:00")


def test_the_attributes_stay_under_the_recorder_limit():
    long_name = {7: {"id": 7, "name": "x" * 2000}}
    sessions = [_visit_session(id=i, pet_id=7, attribution="face") for i in range(20)]
    doc = build_timeline(sessions, long_name, "t6", ROOT, max_bytes=12_000)
    assert len(json.dumps(doc["attributes"])) <= 12_000
    assert doc["attributes"]["sessions"]  # the newest cards survive


def test_an_empty_timeline_reads_unknown():
    doc = build_timeline([], {}, "t6", ROOT)
    assert doc["latest"] is None
    assert doc["attributes"]["sessions"] == []
    assert doc["attributes"]["today"]["counts"]["all"] == 0


def test_each_card_says_which_chips_it_counts_under():
    visit = session_entry(_visit_session(), {}, "t6", ROOT)
    yowl = session_entry(_visit_session(content={"petVoice": 1}), {}, "t6", ROOT)
    seen = session_entry(_visit_session(kind="event", event_kind="pet"), {}, "t6", ROOT)
    assert visit["filters"] == ["toileting"]
    assert yowl["filters"] == ["health_alert", "toileting"]
    assert seen["filters"] == ["pet"]


def test_today_counts_visits_and_their_average_duration():
    today = [_visit_session(duration_sec=60), _visit_session(duration_sec=91),
             _visit_session(duration_sec=None),
             _visit_session(kind="event", event_kind="cleaning")]
    summary = build_timeline([], {}, "t6", ROOT, today=today)["attributes"]["today"]
    assert summary["visits"] == 3
    assert summary["avg_duration"] == 76  # of the two timed visits
    assert (summary["counts"]["all"], summary["counts"]["toileting"],
            summary["counts"]["cleaning"]) == (4, 3, 1)


def test_the_sensor_reads_its_own_topic_for_value_and_attributes():
    timeline = TIMELINE_ENTITIES[0]
    payload = build_discovery_payload(entity=timeline, device_id=DEV, device_type="t6",
                                      device_name="PetKit T6", serial_number="S",
                                      state_topic=f"petkit-local/{DEV}/state")
    assert payload["state_topic"] == f"petkit-local/{DEV}/timeline"
    assert payload["json_attributes_topic"] == f"petkit-local/{DEV}/timeline"
    assert payload["device_class"] == "timestamp"
    assert "value_json.latest" in payload["value_template"]


def test_every_device_that_reports_events_gets_one_and_it_comes_last():
    reg = DeviceRegistry()
    for i, codename in enumerate(("t6", "t4", "d4sh", "w7h")):
        dev = reg.get_or_create(100 + i, codename)
        keys = [e.key for e in get_entities_for_device(dev)]
        assert keys[-1] == "timeline", codename
        assert keys.count("timeline") == 1


# --- publishing ------------------------------------------------------------

def _publisher(registry=None):
    pub = HAPublisher(registry or DeviceRegistry(), {"media_root": ROOT})
    pub._client = FakeMqttClient()
    pub._connected = True
    return pub


def _report(uid, *, ts, related, event_type="10", kind="toilet_visit"):
    return {"event_uid": uid, "related_event": related, "device_id": DEV,
            "device_type": "t6", "event_type": event_type, "event_kind": kind, "ts": ts,
            "content_json": json.dumps({"pet_weight": 3900})}


def _timelines(pub):
    return [json.loads(p) for t, p, kw in pub._client.published
            if t == f"petkit-local/{DEV}/timeline"]


async def test_the_timeline_is_published_on_connect_and_retained(pet_registry, event_store):
    reg = DeviceRegistry()
    reg.get_or_create(DEV, "t6")
    pub = _publisher(reg)
    pub.pet_registry, pub.event_store = pet_registry, event_store
    poppy = await pet_registry.create("Poppy", device_ids=[DEV], weight=3900)
    await pet_registry.record(_report("a:10", ts=T0, related="a"))

    await pub._publish_all_discovery()

    sent = [(t, kw) for t, _, kw in pub._client.published if t.endswith("/timeline")]
    assert sent and all(kw.get("retain") for _, kw in sent)
    cards = _timelines(pub)[-1]["attributes"]["sessions"]
    assert [(c["pet"], c["by"]) for c in cards] == [(poppy["name"], "weight")]


async def test_a_burst_of_reports_rebuilds_the_timeline_once(pet_registry, event_store):
    reg = DeviceRegistry()
    reg.get_or_create(DEV, "t6")
    pub = _publisher(reg)
    pub.pet_registry, pub.event_store = pet_registry, event_store

    for i in range(4):
        await pet_registry.record(_report(f"b:{i}", ts=T0 + i, related="b"))
    # Back to back, as the reports of one visit and its media land: every
    # call while one rebuild is pending joins it.
    for _ in range(4):
        pub.schedule_timeline(DEV, delay=0.01)
    await pub._timeline_tasks[DEV]

    assert len(_timelines(pub)) == 1


async def test_a_broken_store_does_not_break_the_connect(pet_registry):
    reg = DeviceRegistry()
    reg.get_or_create(DEV, "t6")

    class Broken:
        async def query_timeline(self, **kw):
            raise RuntimeError("boom")

    pub = _publisher(reg)
    pub.pet_registry, pub.event_store = pet_registry, Broken()
    await pub._publish_all_discovery()  # must not raise
    assert _timelines(pub) == []
