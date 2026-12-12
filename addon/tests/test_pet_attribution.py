"""Who a visit was: face first, weight as the fallback, the user as the last word.

The device's NPU names a cat only when it recognises a face, and on most visits
it recognises nobody. The scale weighs every one of them, so a visit nobody was
recognised on goes to the ONE pet whose reference weight is within tolerance —
and to nobody when that is ambiguous, because a wrong name is worse than none.
The user can correct any visit from the Timeline, and a correction is final:
neither a device retry nor a late face match may undo it.

Timestamps are realistic epochs on purpose: `pet_visit_stats` cuts "today" at
local midnight, and Windows' `mktime` refuses an epoch as small as 1000.
"""
import json

from aiohttp.test_utils import TestClient, TestServer

from petkit_local.ai.pets import (
    DEFAULT_WEIGHT_TOLERANCE_G,
    WEIGHT_WINDOW_S,
    average_weight,
    plausible,
)
from petkit_local.devices.registry import DeviceRegistry
from petkit_local.events.migrations import backfill_event_rows
from petkit_local.ha.discovery import build_discovery_payload
from petkit_local.ha.entities.pet import PET_SENSORS
from petkit_local.ha.publisher import HAPublisher
from petkit_local.web.hub import EventHub
from petkit_local.web.panel import create_panel_app
from tests._fakes import FakeMqttClient

T0 = 1_780_000_000.0
DEV = 10


def _visit(uid, *, weight=None, pet_ref=None, related="s1", ts=T0, kind="toilet_visit",
           device_id=DEV):
    """One ingested report, shaped like `events/ingest.py` hands it over."""
    content = {}
    if weight is not None:
        content["pet_weight"] = weight
    if pet_ref is not None:
        content["score_info"] = [{"id": pet_ref, "score": 900}]
    return {"event_uid": uid, "related_event": related, "device_id": device_id,
            "device_type": "t5", "event_type": "10", "event_kind": kind, "ts": ts,
            "pet_ref": pet_ref, "content_json": json.dumps(content) if content else None}


async def _cats(pet_registry, device_ids=(DEV,)):
    """İskender 4.6 kg and Poppy 3.9 kg — the household this was tuned for."""
    isk = await pet_registry.create("İskender", device_ids=list(device_ids), weight=4600)
    pop = await pet_registry.create("Poppy", device_ids=list(device_ids), weight=3900)
    return isk["id"], pop["id"]


# --- the weight fallback ----------------------------------------------------

async def test_a_visit_nobody_was_recognised_on_goes_to_the_one_pet_it_weighs_like(
        pet_registry, event_store):
    isk, pop = await _cats(pet_registry)

    await pet_registry.record(_visit("a:10", weight=4510, related="a"))
    await pet_registry.record(_visit("b:10", weight=3820, related="b"))

    rows = {r["event_uid"]: r for r in await event_store.all_events()}
    assert (rows["a:10"]["pet_id"], rows["a:10"]["attribution"]) == (isk, "weight")
    assert (rows["b:10"]["pet_id"], rows["b:10"]["attribution"]) == (pop, "weight")


async def test_a_weight_between_two_cats_names_nobody(pet_registry, event_store):
    """4.25 kg is 350 g from both: out of range for each, so unassigned —
    and a weight inside BOTH ranges is ambiguous, so unassigned too."""
    isk, _ = await _cats(pet_registry)
    row = _visit("x:10", weight=4250)
    await pet_registry.attribute(row)
    assert (row["pet_id"], row["attribution"]) == (None, None)

    await pet_registry.update(isk, weight_tolerance=500)  # İskender now 4.1–5.1
    row = _visit("y:10", weight=4150)  # inside İskender's range AND Poppy's 3.6–4.2
    await pet_registry.attribute(row)
    assert (row["pet_id"], row["attribution"]) == (None, None)


async def test_the_default_tolerance_is_what_a_pet_without_one_gets(pet_registry):
    isk, _ = await _cats(pet_registry)
    inside = _visit("i:10", weight=4600 - DEFAULT_WEIGHT_TOLERANCE_G)
    outside = _visit("o:10", weight=4600 - DEFAULT_WEIGHT_TOLERANCE_G - 1)
    await pet_registry.attribute(inside)
    await pet_registry.attribute(outside)
    assert inside["pet_id"] == isk
    # 4299 g is out of İskender's range and Poppy's (3600–4200) alike.
    assert outside["pet_id"] is None


async def test_a_face_wins_over_a_weight_that_fits_the_cat(pet_registry):
    isk, _ = await _cats(pet_registry)
    # 4.40 kg is inside İskender's range and nobody else's.
    row = _visit("f:10", weight=4400, pet_ref=isk)
    await pet_registry.attribute(row)
    assert (row["pet_id"], row["attribution"]) == (isk, "face")


async def test_a_face_the_scale_rules_out_yields_to_the_cat_it_weighs_like(pet_registry):
    """2026-12-09 09:04: 4.46 kg, 150 g from İskender and 720 g from Poppy,
    and the camera said Poppy -- it saw the cat looking in, not the one on
    the scale."""
    isk, pop = await _cats(pet_registry)
    row = _visit("f:10", weight=4460, pet_ref=pop)
    await pet_registry.attribute(row)
    assert (row["pet_id"], row["attribution"]) == (isk, "weight")


async def test_a_face_stands_when_the_weight_fits_nobody(pet_registry):
    # Both cats at once, or a paw on the edge: the face is the only identity.
    isk, _ = await _cats(pet_registry)
    for uid, grams in (("both:10", 8100), ("paw:10", 1200)):
        row = _visit(uid, weight=grams, pet_ref=isk)
        await pet_registry.attribute(row)
        assert (row["pet_id"], row["attribution"]) == (isk, "face"), grams


async def test_only_a_weighed_toilet_report_is_ever_guessed(pet_registry):
    await _cats(pet_registry)
    appeared = _visit("p:20", weight=4600, kind="pet")
    unweighed = _visit("u:10")
    for row in (appeared, unweighed):
        await pet_registry.attribute(row)
        assert row["pet_id"] is None


async def test_a_pet_assigned_only_to_another_box_is_not_a_candidate(pet_registry):
    await pet_registry.create("Elsewhere", device_ids=[99], weight=4600)
    unassigned = await pet_registry.create("Anywhere", device_ids=[], weight=3900)
    far = _visit("e:10", weight=4600)
    near = _visit("n:10", weight=3900)
    await pet_registry.attribute(far)
    await pet_registry.attribute(near)
    assert far["pet_id"] is None
    assert near["pet_id"] == unassigned["id"]


async def test_a_pet_with_no_weight_is_never_guessed(pet_registry):
    await pet_registry.create("Unweighed", device_ids=[DEV])
    row = _visit("w:10", weight=4000)
    await pet_registry.attribute(row)
    assert row["pet_id"] is None


# --- face results on a different report of the same visit -----------------

async def test_a_weighed_report_inherits_the_face_its_session_already_has(
        pet_registry, event_store):
    isk, _ = await _cats(pet_registry)
    await pet_registry.record(_visit("s:24", pet_ref=isk, kind="pet"))  # recognition first
    await pet_registry.record(_visit("s:10", weight=4400))

    row = {r["event_uid"]: r for r in await event_store.all_events()}["s:10"]
    assert (row["pet_id"], row["attribution"]) == (isk, "face")


async def test_a_late_face_match_confirms_a_weight_guess(pet_registry, event_store):
    _, pop = await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=3900))
    await pet_registry.record(_visit("s:24", pet_ref=pop, kind="pet"))

    row = {r["event_uid"]: r for r in await event_store.all_events()}["s:10"]
    assert (row["pet_id"], row["attribution"]) == (pop, "face")


async def test_a_late_face_match_does_not_take_a_visit_its_weighing_rules_out(
        pet_registry, event_store):
    isk, pop = await _cats(pet_registry)
    pub = _publisher()
    await pet_registry.record(_visit("s:10", weight=4460, ts=_now()), pub)  # İskender
    await pet_registry.record(_visit("s:24", pet_ref=pop, kind="pet", ts=_now()), pub)

    rows = {r["event_uid"]: r for r in await event_store.all_events()}
    assert (rows["s:10"]["pet_id"], rows["s:10"]["attribution"]) == (isk, "weight")
    # The sighting is not named Poppy either: the visit was not hers.
    assert (rows["s:24"]["pet_id"], rows["s:24"]["attribution"]) == (None, None)
    assert (await event_store.pet_visit_stats(pop))["visits_today"] == 0


async def test_an_early_face_match_the_weighing_rules_out_is_dropped(pet_registry, event_store):
    isk, pop = await _cats(pet_registry)
    pub = _publisher()
    await pet_registry.record(_visit("s:24", pet_ref=pop, kind="pet"), pub)  # face first
    await pet_registry.record(_visit("s:10", weight=4460), pub)

    rows = {r["event_uid"]: r for r in await event_store.all_events()}
    assert (rows["s:10"]["pet_id"], rows["s:10"]["attribution"]) == (isk, "weight")
    assert (rows["s:24"]["pet_id"], rows["s:24"]["attribution"]) == (None, None)
    # Poppy had the sighting for a moment, so her stats were republished.
    assert any(t == f"petkit-local/pet/{pop}/state" for t, _, _ in pub._client.published[-6:])


async def test_a_wrong_face_weight_is_not_learned_by_either_cat(pet_registry):
    isk, pop = await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=4460, pet_ref=pop))
    assert (await pet_registry.get(pop))["learned_weight"] is None
    assert (await pet_registry.get(isk))["learned_weight"] == 4460


# --- manual correction -------------------------------------------------------

async def test_a_correction_moves_the_whole_visit_and_nothing_else(pet_registry, event_store):
    isk, pop = await _cats(pet_registry)
    await pet_registry.record(_visit("s:pet_in", kind="toilet_visit"))  # never attributed
    await pet_registry.record(_visit("s:10", weight=3900))  # Poppy, by weight
    anchor = {r["event_uid"]: r for r in await event_store.all_events()}["s:10"]

    row = await pet_registry.reassign(anchor["id"], isk)

    assert (row["pet_id"], row["attribution"]) == (isk, "manual")
    rows = {r["event_uid"]: r for r in await event_store.all_events()}
    assert (rows["s:10"]["pet_id"], rows["s:10"]["attribution"]) == (isk, "manual")
    # The pet_in half stays unattributed, so visits_today still counts one.
    assert (rows["s:pet_in"]["pet_id"], rows["s:pet_in"]["attribution"]) == (None, None)


async def test_a_correction_survives_a_device_retry_and_a_late_face(pet_registry, event_store):
    isk, pop = await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=4600))
    anchor = (await event_store.all_events())[0]
    await pet_registry.reassign(anchor["id"], pop)

    await pet_registry.record(_visit("s:10", weight=4600))  # the device retries
    await pet_registry.record(_visit("s:24", pet_ref=isk, kind="pet"))  # face says İskender

    row = await event_store.get_event(anchor["id"])
    assert (row["pet_id"], row["attribution"]) == (pop, "manual")


async def test_nobody_is_a_correction_too(pet_registry, event_store):
    await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=4600))
    anchor = (await event_store.all_events())[0]
    await pet_registry.reassign(anchor["id"], None)

    await pet_registry.record(_visit("s:10", weight=4600))
    row = await event_store.get_event(anchor["id"])
    assert (row["pet_id"], row["attribution"]) == (None, "manual")


async def test_binding_an_alias_leaves_a_correction_alone(pet_registry, event_store):
    isk, pop = await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=3900, pet_ref=101392625))
    await pet_registry.record(_visit("t:10", weight=3900, pet_ref=101392625, related="t"))
    corrected = {r["event_uid"]: r for r in await event_store.all_events()}["s:10"]
    await pet_registry.reassign(corrected["id"], pop)

    assert await event_store.bind_pet_ref(101392625, isk) == 1
    rows = {r["event_uid"]: r for r in await event_store.all_events()}
    assert (rows["s:10"]["pet_id"], rows["s:10"]["attribution"]) == (pop, "manual")
    assert (rows["t:10"]["pet_id"], rows["t:10"]["attribution"]) == (isk, "face")


# --- learning -----------------------------------------------------------------

async def test_a_certain_visit_teaches_the_reference_weight(pet_registry):
    isk, _ = await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=4500, pet_ref=isk))
    assert (await pet_registry.get(isk))["learned_weight"] == 4500

    # A retry of the same report is not a second visit.
    await pet_registry.record(_visit("s:10", weight=4500, pet_ref=isk))
    assert (await pet_registry.get(isk))["learned_weight"] == 4500


async def test_the_weight_is_the_average_of_three_days_with_no_step_limit(pet_registry):
    isk, _ = await _cats(pet_registry)
    day = 86400
    # Four days ago: outside the window by the time the last one lands.
    for i, (ts, w) in enumerate([(T0, 4400), (T0 + 2 * day, 4700), (T0 + 3 * day, 4750),
                                 (T0 + 4 * day, 4800)]):
        await pet_registry.record(_visit(f"s:{i}", weight=w, pet_ref=isk, related=f"r{i}",
                                         ts=ts))
    assert (await pet_registry.get(isk))["learned_weight"] == 4750  # (4700+4750+4800)/3


async def test_a_weight_guess_teaches_too(pet_registry):
    # A cat the camera rarely recognises must still be learned.
    _, pop = await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=4000))
    assert (await pet_registry.get(pop))["learned_weight"] == 4000


async def test_a_correction_teaches_the_pet_it_names_a_plausible_weight(pet_registry,
                                                                        event_store):
    isk, pop = await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=4250))  # between the cats: nobody
    await pet_registry.record(_visit("s:11", weight=3850, related="s2", ts=T0 + 60))
    first, second = (await event_store.all_events())[:2]
    # 350 g from her: the user's word names the visit, not her weight.
    await pet_registry.reassign(first["id"], isk)
    assert (await pet_registry.get(isk))["learned_weight"] is None
    await pet_registry.reassign(second["id"], pop)
    assert (await pet_registry.get(pop))["learned_weight"] == 3850


def test_an_odd_weighing_is_discarded_and_the_rest_averaged():
    tol = DEFAULT_WEIGHT_TOLERANCE_G
    # Two cats on the scale read as one 8 kg cat: not this cat's weight.
    assert not plausible(4600, 8100, tol)
    assert not plausible(4600, 1200, tol)
    assert plausible(4600, 4890, tol) and plausible(None, 8100, tol)
    readings = [(T0, 4600), (T0 + 60, 8100), (T0 + 120, 4650), (T0 + 180, 4560)]
    assert average_weight(readings, 4600, tol) == 4603.333333333333
    # Only the window that ends at the newest weighing counts.
    old = [(T0 - WEIGHT_WINDOW_S - 1, 4000)]
    assert average_weight(old + readings, 4600, tol) == 4603.333333333333
    assert average_weight([], 4600, tol) is None


async def test_an_8_kg_face_visit_does_not_move_the_cat(pet_registry):
    isk, _ = await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=8100, pet_ref=isk))
    assert (await pet_registry.get(isk))["learned_weight"] is None  # still the 4.6 kg set


async def test_relearning_heals_a_weight_carried_off_by_one_odd_weighing(pet_registry):
    isk, _ = await _cats(pet_registry)
    # How it went before the check: one 8.1 kg visit pulled 4.6 kg to 5.3 kg,
    # after which none of her real weighings were within reach any more.
    await pet_registry.update(isk, learned_weight=5300)
    for i, w in enumerate([4580, 4620, 8100, 4600, 4570, 4610, 4590]):
        await pet_registry.record(_visit(f"s:{i}", weight=w, pet_ref=isk, related=f"r{i}",
                                         ts=T0 + i * 3600))
    assert await pet_registry.relearn_weights(now=T0 + 86400) == 1
    assert (await pet_registry.get(isk))["learned_weight"] == 4595  # the six real ones
    # A second run finds nothing to change.
    assert await pet_registry.relearn_weights(now=T0 + 86400) == 0


async def test_last_visit_weight_skips_an_implausible_weighing(pet_registry, event_store):
    isk, _ = await _cats(pet_registry)
    await pet_registry.record(_visit("s:1", weight=4590, pet_ref=isk, related="a", ts=T0))
    await pet_registry.record(_visit("s:2", weight=8100, pet_ref=isk, related="b",
                                     ts=T0 + 600))
    pet = await pet_registry.get(isk)
    stats = await event_store.pet_visit_stats(isk, now=T0 + 900,
                                              plausible=pet_registry.plausible_weight(pet))
    assert stats["last_visit_weight"] == 4590
    raw = await event_store.pet_visit_stats(isk, now=T0 + 900)
    assert raw["last_visit_weight"] == 8100


# --- two cats at once ----------------------------------------------------------

async def test_a_visit_can_be_both_cats_and_counts_for_each(pet_registry, event_store):
    """They sometimes go in together, and the scale reads them as one 8.5 kg cat."""
    isk, pop = await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=8500, ts=_now()))
    anchor = (await event_store.all_events())[0]
    pub = _publisher()

    row = await pet_registry.reassign(anchor["id"], isk, pub, co_pet_id=pop)

    assert (row["pet_id"], row["co_pet_id"], row["attribution"]) == (isk, pop, "manual")
    for pid in (isk, pop):
        assert (await event_store.pet_visit_stats(pid))["visits_today"] == 1
        # Both weighed together: that is neither cat's weight to learn.
        assert (await pet_registry.get(pid))["learned_weight"] is None
    published = {t for t, _, _ in pub._client.published}
    assert {f"petkit-local/pet/{isk}/state", f"petkit-local/pet/{pop}/state"} <= published


async def test_a_visit_is_counted_once_however_many_reports_name_the_cat(
        pet_registry, event_store):
    """The weight check and the visit summary share one session, and a face
    match can name both: Poppy reached "8 visits" on a day of 7 in total."""
    isk, pop = await _cats(pet_registry)
    now = _now()
    await pet_registry.record(_visit("a:9", weight=3900, pet_ref=pop, related="a", ts=now))
    await pet_registry.record(_visit("a:10", weight=3900, pet_ref=pop, related="a", ts=now + 5))
    await pet_registry.record(_visit("b:10", weight=4500, related="b", ts=now + 60))

    assert (await event_store.pet_visit_stats(pop))["visits_today"] == 1
    assert (await event_store.pet_visit_stats(isk))["visits_today"] == 1


async def test_a_shared_visit_is_not_either_cats_last_weight(pet_registry, event_store):
    isk, pop = await _cats(pet_registry)
    await pet_registry.record(_visit("a:10", weight=4580, pet_ref=isk, related="a", ts=T0))
    await pet_registry.record(_visit("b:10", weight=8500, related="b", ts=T0 + 600))
    shared = {r["event_uid"]: r for r in await event_store.all_events()}["b:10"]
    await pet_registry.reassign(shared["id"], isk, co_pet_id=pop)

    stats = await event_store.pet_visit_stats(isk, now=T0 + 900)
    assert stats["last_visit_ts"] == T0 + 600  # the shared visit IS her last visit
    assert stats["last_visit_weight"] == 4580  # but her weight is from the solo one
    assert (await event_store.pet_visit_stats(pop, now=T0 + 900))["last_visit_weight"] is None


async def test_both_cats_survive_a_retry_and_reach_a_late_report(pet_registry, event_store):
    isk, pop = await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=8500))
    anchor = (await event_store.all_events())[0]
    await pet_registry.reassign(anchor["id"], isk, co_pet_id=pop)

    await pet_registry.record(_visit("s:10", weight=8500))  # the device retries
    await pet_registry.record(_visit("s:11", weight=8500))  # another weighed report
    rows = {r["event_uid"]: r for r in await event_store.all_events()}
    for uid in ("s:10", "s:11"):
        assert (rows[uid]["pet_id"], rows[uid]["co_pet_id"]) == (isk, pop), uid


async def test_correcting_back_to_one_cat_drops_the_other(pet_registry, event_store):
    isk, pop = await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=4600, ts=_now()))
    anchor = (await event_store.all_events())[0]
    await pet_registry.reassign(anchor["id"], isk, co_pet_id=pop)
    pub = _publisher()

    await pet_registry.reassign(anchor["id"], isk, pub)

    row = await event_store.get_event(anchor["id"])
    assert (row["pet_id"], row["co_pet_id"]) == (isk, None)
    assert (await event_store.pet_visit_stats(pop))["visits_today"] == 0
    # Poppy lost the visit, so her stats were republished.
    assert f"petkit-local/pet/{pop}/state" in {t for t, _, _ in pub._client.published}


async def test_nobody_has_no_second_cat(pet_registry, event_store):
    _, pop = await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=4600))
    anchor = (await event_store.all_events())[0]
    row = await pet_registry.reassign(anchor["id"], None, co_pet_id=pop)
    assert (row["pet_id"], row["co_pet_id"]) == (None, None)


# --- storage ------------------------------------------------------------------

async def test_existing_attributed_rows_are_backfilled_as_face(event_store):
    await event_store.upsert_event({"event_uid": "old", "device_id": DEV, "pet_id": 3,
                                    "event_kind": "toilet_visit", "ts": T0})
    await backfill_event_rows(event_store)
    assert (await event_store.all_events())[0]["attribution"] == "face"


async def test_visit_stats_say_how_the_last_visit_was_attributed(pet_registry, event_store):
    _, pop = await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=3900))
    stats = await event_store.pet_visit_stats(pop, now=T0 + 60)
    assert stats["last_visit_attribution"] == "weight"
    assert stats["visits_today"] == 1


# --- Home Assistant -------------------------------------------------------------

def _publisher():
    pub = HAPublisher(DeviceRegistry(), {})
    pub._client = FakeMqttClient()
    pub._connected = True
    return pub


async def test_every_pet_is_published_on_connect_so_nothing_reads_unknown(
        pet_registry, event_store):
    isk, pop = await _cats(pet_registry)
    pub = _publisher()
    pub.pet_registry, pub.event_store = pet_registry, event_store

    await pub._publish_all_discovery()

    states = {t: json.loads(p)["state"] for t, p, _ in pub._client.published
              if t.startswith("petkit-local/pet/") and t.endswith("/state")}
    assert set(states) == {f"petkit-local/pet/{isk}/state", f"petkit-local/pet/{pop}/state"}
    assert all(s["visitsToday"] == 0 for s in states.values())


async def test_a_pet_that_fails_to_publish_does_not_break_the_connect(pet_registry, event_store):
    await _cats(pet_registry)

    class Broken:
        async def all(self):
            raise RuntimeError("boom")

    pub = _publisher()
    pub.pet_registry, pub.event_store = Broken(), event_store
    await pub._publish_all_discovery()  # must not raise


def test_last_visit_carries_the_attribution_as_an_attribute():
    last_visit = next(e for e in PET_SENSORS if e.key == "last_visit")
    payload = build_discovery_payload(entity=last_visit, device_id=1, device_type="pet",
                                      device_name="Poppy", serial_number="pet-1",
                                      state_topic="petkit-local/pet/1/state",
                                      identifiers=["petkit_pet_1"])
    assert payload["json_attributes_topic"] == "petkit-local/pet/1/state"
    assert "state.lastVisitAttributes" in payload["json_attributes_template"]
    # The other pet sensors stay attribute-free.
    others = [e for e in PET_SENSORS if e.key != "last_visit"]
    assert not any(e.attributes_path for e in others)


async def test_the_published_state_says_how_the_last_visit_was_attributed(
        pet_registry, event_store):
    _, pop = await _cats(pet_registry)
    pub = _publisher()
    await pet_registry.record(_visit("s:10", weight=3900, ts=_now()), pub)
    msgs = [json.loads(p) for t, p, _ in pub._client.published
            if t == f"petkit-local/pet/{pop}/state"]
    assert msgs[-1]["state"]["lastVisitAttributes"] == {"attribution": "weight"}


def _now():
    import time
    return time.time()


# --- the panel ------------------------------------------------------------------

async def _panel(pet_registry, store):
    reg = DeviceRegistry()
    reg.get_or_create(petkit_id=DEV, device_type="t5", serial_number="SN10")
    cfg = {"api_url": "http://x/6/", "capture": False, "capture_dir": "/nope"}
    app = create_panel_app(reg, None, EventHub(), cfg, store)
    app["pet_registry"] = pet_registry
    app["event_store"] = store
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


async def test_the_timeline_endpoint_corrects_a_visit(pet_registry, event_store):
    isk, _ = await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=3900))
    anchor = (await event_store.all_events())[0]
    client = await _panel(pet_registry, event_store)
    try:
        r = await client.post(f"/api/timeline/{anchor['id']}/pet", json={"pet_id": isk})
        assert r.status == 200
        assert (await r.json())["event"] == {"id": anchor["id"], "pet_id": isk,
                                             "co_pet_id": None, "attribution": "manual"}

        assert (await client.post(f"/api/timeline/{anchor['id']}/pet",
                                  json={"pet_id": 999})).status == 404
        assert (await client.post("/api/timeline/424242/pet",
                                  json={"pet_id": isk})).status == 404
        assert (await client.post(f"/api/timeline/{anchor['id']}/pet",
                                  json={})).status == 400

        detail = await (await client.get(f"/api/timeline/{anchor['id']}")).json()
        assert detail["event"]["attribution"] == "manual"
    finally:
        await client.close()


async def test_the_timeline_endpoint_sets_both_cats(pet_registry, event_store):
    isk, pop = await _cats(pet_registry)
    await pet_registry.record(_visit("s:10", weight=8500, ts=_now()))
    anchor = (await event_store.all_events())[0]
    client = await _panel(pet_registry, event_store)
    try:
        r = await client.post(f"/api/timeline/{anchor['id']}/pet",
                              json={"pet_id": isk, "co_pet_id": pop})
        assert (await r.json())["event"]["co_pet_id"] == pop
        assert (await client.post(f"/api/timeline/{anchor['id']}/pet",
                                  json={"pet_id": isk, "co_pet_id": 999})).status == 404

        # The card names both, and filtering on either cat finds it.
        for pid in (isk, pop):
            day = await (await client.get(f"/api/timeline?pet={pid}")).json()
            [card] = day["sessions"]
            assert (card["pet_id"], card["co_pet_id"]) == (isk, pop)
            assert card["co_pet_name"] == "Poppy"
    finally:
        await client.close()


async def test_weights_are_set_in_grams_and_garbage_is_skipped(pet_registry, event_store):
    isk, _ = await _cats(pet_registry)
    await pet_registry.update(isk, learned_weight=4550)
    client = await _panel(pet_registry, event_store)
    try:
        r = await client.post(f"/api/pets/{isk}", json={"weight": 4700, "weight_tolerance": 250})
        pet = (await r.json())["pet"]
        assert (pet["weight"], pet["weight_tolerance"]) == (4700, 250)
        # A new configured weight means the learned one was learning the wrong thing.
        assert pet["learned_weight"] is None

        r = await client.post(f"/api/pets/{isk}", json={"weight": -3, "weight_tolerance": "abc"})
        pet = (await r.json())["pet"]
        assert (pet["weight"], pet["weight_tolerance"]) == (4700, 250)

        r = await client.post(f"/api/pets/{isk}", json={"weight_tolerance": None})
        assert (await r.json())["pet"]["weight_tolerance"] is None
    finally:
        await client.close()


# --- midnight ----------------------------------------------------------------------

class _Stop(Exception):
    pass


async def test_every_pet_is_republished_once_when_the_local_day_changes():
    """Stats are only recomputed when an event lands, so without this Visits
    Today kept yesterday's count until the first visit after midnight."""
    from datetime import datetime, timedelta

    almost_midnight = (datetime(2026, 11, 30) + timedelta(days=1, seconds=-90)).timestamp()
    now = [almost_midnight]
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > 3:
            raise _Stop
        now[0] += seconds

    pub = _publisher()
    calls = []

    async def publish_all_pets():
        calls.append(now[0])

    pub.publish_all_pets = publish_all_pets
    try:
        await pub.pet_day_rollover(max_sleep=60, clock=lambda: now[0], sleep=fake_sleep)
    except _Stop:
        pass

    # 60s (capped), then up to one second past midnight, then two quiet waits.
    assert sleeps[0] == 60
    assert len(calls) == 1
    midnight = datetime(2026, 12, 1).timestamp()
    assert midnight <= calls[0] <= midnight + 2
