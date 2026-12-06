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
from petkit_local.ha.timeline import (
    PAGE_REQUEST,
    PET_COMMAND,
    PET_REQUEST,
    build_timeline,
    session_entry,
)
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


def test_a_visit_both_cats_made_names_both():
    pets = {7: {"id": 7, "name": "Poppy"}, 8: {"id": 8, "name": "Iskender"}}
    e = session_entry(_visit_session(pet_id=7, co_pet_id=8, attribution="manual"),
                      pets, "t6", ROOT)
    assert (e["pet"], e["by"], e["pids"]) == ("Poppy & Iskender", "manual", [7, 8])


def test_only_a_visit_carries_who_it_is_on():
    assert session_entry(_visit_session(), {}, "t6", ROOT)["pids"] == []
    seen = session_entry(_visit_session(kind="event", event_kind="pet"), {}, "t6", ROOT)
    assert "pids" not in seen


def test_a_deleted_pet_names_nobody():
    """A pet can be deleted while its visits remain."""
    e = session_entry(_visit_session(pet_id=99, attribution="face"), {}, "t6", ROOT)
    assert (e["pet"], e["by"]) == (None, None)


def _file(role, name, **kw):
    """One ready media row under the T6's folder."""
    path = os.path.join(ROOT, "T6", role, "2026-12-01", name)
    return {"category": kw.pop("category"), "status": "ready", "media_path": path, **kw}


def _visit_media():
    return [
        _file("Snapshots", "10-00-00 Toilet visit.jpg", category="eventImage"),
        _file("Clips", "10-00-06 Toilet visit.mp4", category="dynamicVideo"),
        _file("Playback", "10-00-00 Toilet visit.mp4", category="fullVideo",
              stitch_state="stitched"),
        _file("Timelapse", "10-00-00 Toilet visit.mp4", category="cloudDouble",
              stitch_state="stitched"),
    ]


def test_a_card_offers_every_recording_the_panel_does():
    e = session_entry(_visit_session(media=_visit_media()), {}, "t6", ROOT)
    assert e["m"] == {
        "still": "T6/Snapshots/2026-12-01/10-00-00 Toilet visit.jpg",
        "clip": "T6/Clips/2026-12-01/10-00-06 Toilet visit.mp4",
        "full": "T6/Playback/2026-12-01/10-00-00 Toilet visit.mp4",
        "lapse": "T6/Timelapse/2026-12-01/10-00-00 Toilet visit.mp4",
    }


def test_a_playback_still_being_stitched_is_not_offered_as_a_fragment():
    chunk = _file("Playback", "10-00-00 chunk.ts", category="fullVideo")
    pending = {"category": "fullVideo", "status": "pending", "media_path": None}
    e = session_entry(_visit_session(media=[chunk, pending]), {}, "t6", ROOT)
    assert e["m"] == {"wait": True}


def test_a_file_outside_the_media_root_is_not_offered():
    outside = os.path.join(os.sep, "data", "x.jpg")
    media = [{"category": "eventImage", "status": "ready", "media_path": outside}]
    assert "m" not in session_entry(_visit_session(media=media), {}, "t6", ROOT)


def test_a_visit_carries_its_cleaning_steps_with_their_own_media():
    """Like the panel: the cleaning's clip and waste photos hang off the
    cleaning line, and the low-level steps without media are left out."""
    waste = [_file("Waste", f"10-05-00 Check waste {i}.jpg", category="wasteCheck")
             for i in (1, 2, 3)]
    clip = _file("Clips", "10-03-00 Cleaning.mp4", category="dynamicVideo")
    subs = [
        {"event_type": "5", "ts": T0 + 200, "detail": False, "content": {}, "media": []},
        {"event_type": "99", "ts": T0 + 210, "detail": True, "content": {}, "media": []},
        {"event_type": "6", "ts": T0 + 330, "detail": False, "content": {},
         "media": [clip, *waste]},
    ]
    e = session_entry(_visit_session(sub_events=subs), {}, "t6", ROOT)
    assert [s["ts"] for s in e["steps"]] == [T0 + 200, T0 + 330]
    assert all(s["label"] for s in e["steps"])
    assert "m" not in e["steps"][0]
    assert e["steps"][1]["m"]["clip"] == "T6/Clips/2026-12-01/10-03-00 Cleaning.mp4"
    assert len(e["steps"][1]["m"]["waste"]) == 3
    assert e["steps"][1]["m"]["still"] == e["steps"][1]["m"]["waste"][0]


def test_the_shared_device_folder_is_sent_once():
    doc = build_timeline([_visit_session(media=_visit_media())], {}, "t6", ROOT)
    attrs = doc["attributes"]
    assert attrs["dir"] == "T6"
    assert attrs["sessions"][0]["m"]["full"] == "Playback/2026-12-01/10-00-00 Toilet visit.mp4"


def test_the_folder_is_kept_when_not_every_path_shares_it():
    other = {"category": "eventImage", "status": "ready",
             "media_path": os.path.join(ROOT, "D4SH", "Snapshots", "x.jpg")}
    doc = build_timeline([_visit_session(media=_visit_media()),
                          _visit_session(id=2, media=[other])], {}, "t6", ROOT)
    assert doc["attributes"]["dir"] == ""
    assert doc["attributes"]["sessions"][1]["m"]["still"] == "D4SH/Snapshots/x.jpg"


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


# --- correcting a visit from Home Assistant ---------------------------------

class _Msg:
    def __init__(self, topic, payload):
        self.topic, self.payload = topic, payload.encode()


async def _visit_in_store(pet_registry, event_store, device_id=DEV):
    await pet_registry.record(_report("c:10", ts=T0, related="c") | {"device_id": device_id})
    return (await event_store.all_events())[-1]["id"]


async def test_the_card_names_who_it_can_pick_and_where_to_send_it(pet_registry, event_store):
    reg = DeviceRegistry()
    reg.get_or_create(DEV, "t6")
    pub = _publisher(reg)
    pub.pet_registry, pub.event_store = pet_registry, event_store
    here = await pet_registry.create("Poppy", device_ids=[DEV])
    anywhere = await pet_registry.create("Iskender")
    await pet_registry.create("Feeder cat", device_ids=[999])

    await pub.publish_timeline(reg.get(DEV))

    attrs = _timelines(pub)[-1]["attributes"]
    assert attrs["device"] == DEV
    assert sorted(attrs["pets"]) == sorted([[here["id"], "Poppy"], [anywhere["id"], "Iskender"]])


async def test_a_card_can_set_both_cats_over_mqtt(pet_registry, event_store):
    reg = DeviceRegistry()
    reg.get_or_create(DEV, "t6")
    pub = _publisher(reg)
    pub.pet_registry, pub.event_store = pet_registry, event_store
    a = (await pet_registry.create("Poppy", device_ids=[DEV]))["id"]
    b = (await pet_registry.create("Iskender", device_ids=[DEV]))["id"]
    event_id = await _visit_in_store(pet_registry, event_store)

    await pub._commands.handle_command(_Msg(
        f"petkit-local/{DEV}/cmd/{PET_COMMAND}", json.dumps({"event": event_id, "pets": [a, b]})))

    row = await event_store.get_event(event_id)
    assert (row["pet_id"], row["co_pet_id"], row["attribution"]) == (a, b, "manual")


async def test_a_bad_correction_changes_nothing(pet_registry, event_store):
    reg = DeviceRegistry()
    reg.get_or_create(DEV, "t6")
    pub = _publisher(reg)
    pub.pet_registry, pub.event_store = pet_registry, event_store
    a = (await pet_registry.create("Poppy", device_ids=[DEV]))["id"]
    event_id = await _visit_in_store(pet_registry, event_store)
    before = await event_store.get_event(event_id)

    for payload in ("nope", json.dumps({"event": event_id}),
                    json.dumps({"event": event_id, "pets": [a, a]}),
                    json.dumps({"event": event_id, "pets": [a, 999]}),
                    json.dumps({"event": event_id, "pets": [1, 2, 3]})):
        assert await pub.apply_pet_command(DEV, payload) is False, payload
    # Another device's topic cannot touch this device's visits.
    assert await pub.apply_pet_command(DEV + 1, json.dumps({"event": event_id,
                                                            "pets": [a]})) is False
    assert await event_store.get_event(event_id) == before


# --- a page of one day, for petkit-card's day picker and endless scroll ------

def _seen(i, ts):
    return {"kind": "event", "id": i, "event_kind": "pet", "event_type": "8",
            "ts": ts, "display_ts": ts, "content": {}, "state": {}, "media": []}


def test_a_page_continues_below_a_timestamp_and_says_whether_there_is_more():
    from petkit_local.ha.timeline import build_page
    day = [_seen(i, T0 - i * 60) for i in range(200)]   # newest first
    first = build_page(day, {}, "d4sh", ROOT, req="r1", date="2026-05-28")
    attrs = first["attributes"]
    assert first["req"] == "r1" and attrs["req"] == "r1"
    assert attrs["more"] is True and 0 < len(attrs["sessions"]) < 200
    assert len(json.dumps(attrs)) <= 12_000
    assert attrs["counts"]["all"] == 200 and attrs["counts"]["pet"] == 200

    last_ts = attrs["sessions"][-1]["ts"]
    second = build_page(day, {}, "d4sh", ROOT, req="r2", date="2026-05-28",
                        before=last_ts)["attributes"]
    assert second["sessions"][0]["ts"] < last_ts
    seen = {s["id"] for s in attrs["sessions"]} & {s["id"] for s in second["sessions"]}
    assert not seen


def test_a_page_keeps_only_the_chip_asked_for():
    from petkit_local.ha.timeline import build_page
    day = [_seen(1, T0), _visit_session(id=2, ts=T0 - 60, display_ts=T0 - 60)]
    page = build_page(day, {}, "t6", ROOT, req="x", date="d", filt="toileting")["attributes"]
    assert [s["id"] for s in page["sessions"]] == [2]
    assert page["more"] is False
    assert page["counts"]["all"] == 2  # the chips still count the whole day


async def test_a_page_request_is_answered_on_its_own_topic(pet_registry, event_store):
    reg = DeviceRegistry()
    reg.get_or_create(DEV, "t6")
    pub = _publisher(reg)
    pub.pet_registry, pub.event_store = pet_registry, event_store
    await pet_registry.record(_report("p:10", ts=T0, related="p"))

    from datetime import datetime
    day = datetime.fromtimestamp(T0).strftime("%Y-%m-%d")
    assert await pub.publish_timeline_page(DEV, json.dumps({"req": "abc", "date": day}))
    sent = [(json.loads(p), kw) for t, p, kw in pub._client.published
            if t == f"petkit-local/{DEV}/timeline_page"]
    doc, kw = sent[-1]
    assert doc["req"] == "abc" and not kw.get("retain")
    assert len(doc["attributes"]["sessions"]) == 1
    # Junk on an open topic is dropped, not raised.
    for junk in ("not json", "[]", json.dumps({"before": "soon", "date": 5})):
        await pub.publish_timeline_page(DEV, junk)


async def test_any_user_can_ask_through_the_request_text_entities(pet_registry, event_store):
    # mqtt.publish is admin-only in HA; text.set_value on these entities is not,
    # and HA turns it into a publish on the entity's own command topic.
    reg = DeviceRegistry()
    reg.get_or_create(DEV, "t6")
    pub = _publisher(reg)
    pub.pet_registry, pub.event_store = pet_registry, event_store
    keys = {e.key: e for e in get_entities_for_device(reg.get(DEV))}
    for suffix in (PAGE_REQUEST, PET_REQUEST):
        disc = build_discovery_payload(keys[suffix], DEV, "t6", "Box", "SN", "s")
        assert disc["command_topic"] == f"petkit-local/{DEV}/cmd/{suffix}"
        assert disc["max"] == 255

    a = (await pet_registry.create("Poppy", device_ids=[DEV]))["id"]
    event_id = await _visit_in_store(pet_registry, event_store)
    await pub._commands.handle_command(_Msg(
        f"petkit-local/{DEV}/cmd/{PET_REQUEST}", json.dumps({"event": event_id, "pets": [a]})))
    assert (await event_store.get_event(event_id))["pet_id"] == a

    await pub._commands.handle_command(_Msg(
        f"petkit-local/{DEV}/cmd/{PAGE_REQUEST}", json.dumps({"req": "xyz"})))
    pages = [json.loads(p) for t, p, kw in pub._client.published
             if t == f"petkit-local/{DEV}/timeline_page"]
    assert pages and pages[-1]["req"] == "xyz"


async def test_a_stream_request_warms_cools_and_can_be_exclusive():
    reg = DeviceRegistry()
    reg.get_or_create(DEV, "t6")
    reg.get_or_create(DEV + 1, "d4sh")
    pub = _publisher(reg)
    calls = []

    class _Go2rtc:
        def warm(self, device, seconds):
            calls.append(("warm", device.petkit_id, seconds))
            return True

        def cool(self, device=None, *, keep=None):
            calls.append(("cool", device and device.petkit_id, keep and keep.petkit_id))

    pub.go2rtc = _Go2rtc()
    await pub._commands.handle_command(_Msg(
        f"petkit-local/{DEV}/cmd/stream_request", json.dumps({"warm": 60, "exclusive": True})))
    assert calls == [("cool", None, DEV), ("warm", DEV, 60.0)]
    calls.clear()
    assert await pub.apply_stream_command(DEV + 1, json.dumps({"cool": True})) is False
    assert calls == [("cool", DEV + 1, None)]
    for junk in ("nope", "[]", json.dumps({"warm": "soon"})):
        assert await pub.apply_stream_command(DEV, junk) is False
