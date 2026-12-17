"""dev_feed_get — the feeder's scheduled meals.

A feeder dispenses on its own clock, from the schedule it fetches here; the
server is not in the loop at feeding time. So the answer must always be a
well-formed schedule — an unidentified device gets an empty-but-valid one rather
than an error, which leaves it dispensing nothing instead of retrying forever.

Everything below matches 21 real cloud responses captured from a D4SH on
2026-08-12 (proxy capture, `proxy_http.jsonl`):

* Meal times — ``t`` in ``schedule[].it[]`` — are SECONDS since local midnight
  (``n_46560`` fires at 12:56:00), not the minutes every other schedule on
  these devices counts. The ``n_`` id suffix is that same seconds value.
* ``latest[]`` lists the concrete feeds firing TODAY OR TOMORROW (local days),
  nothing further out: a Sunday meal polled on Wednesday is in ``schedule``
  but never in ``latest``. Each entry's ``t`` is a live countdown — seconds
  from now, floored, recomputed on every poll. Ids: ``s_YYYYMMDD_SSSSS`` is a
  concrete instance of a recurring meal (suffix = the meal's ``t``),
  ``d_YYYYMMDD_SSSSS`` a one-off deferred feed.
* ``nextTick`` is the countdown of the LAST ``latest`` entry — re-poll when
  the final listed feed has fired — and the constant 86340 when ``latest`` is
  empty (all five empty-schedule captures), i.e. try again in about a day.
"""
from __future__ import annotations

import json
import time

from aiohttp import web

from petkit_local.http.handlers._common import request_device

#: What the cloud returns for ``nextTick`` when ``latest`` is empty — the
#: constant 86340 (23h59m) in every such capture, never a computed value.
_EMPTY_TICK = 86340
_EMPTY_GROUP = {"re": "1,2,3,4,5,6,7", "it": [], "itemJsonString": "[]"}

#: ``itemJsonString`` serialization matching the cloud byte-for-byte: keys in
#: alphabetical order (``a1``, ``a2``, ``id``, ``t``), no whitespace.
_ITEM_JSON = dict(separators=(",", ":"), sort_keys=True)


def _local_midnight(now: float, day_offset: int) -> float:
    """Local midnight ``day_offset`` days after the day containing ``now``.

    Re-localized through ``mktime`` rather than ``+ 86400`` — DST makes days
    23 and 25 hours long.
    """
    lt = time.localtime(now)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + day_offset,
                        0, 0, 0, 0, 0, -1))


def migrate_minute_schedule(feed: dict) -> bool:
    """One-time repair of a schedule saved by the 2.0.0/2.0.1 panel.

    That editor stored meal ``t`` in MINUTES since midnight; the wire unit is
    SECONDS (confirmed against the cloud 2026-08-12), so a stored 1082 had the
    device feeding at 00:18 instead of 18:02. Every value the old editor could
    produce is below 1440, so a schedule whose meals ALL are — and that no
    current save has stamped ``v: 2`` — is minute data: convert, and rewrite
    each id to the cloud's ``n_<seconds>`` scheme. A post-fix schedule whose
    meals genuinely all fall before 00:24 carries the stamp and is left alone.
    """
    if feed.get("v") == 2:
        return False
    meals = [it for g in feed.get("schedule") or [] if isinstance(g, dict)
             for it in g.get("it") or [] if isinstance(it, dict)]
    feed["v"] = 2
    if not meals or any(not isinstance(it.get("t"), int)
                        or not 0 <= it["t"] < 1440 for it in meals):
        return False
    for it in meals:
        it["t"] *= 60
        it["id"] = f"n_{it['t']}"
    for g in feed.get("schedule") or []:
        if isinstance(g, dict) and "it" in g:
            g["itemJsonString"] = json.dumps(g["it"], **_ITEM_JSON)
    return True


#: ``feed_schedule`` key holding the meal instances cancelled for one day —
#: ``s_YYYYMMDD_SSSSS`` ids, the same ones ``latest[]`` names. A skipped meal is
#: left out of ``latest``, so the device is never handed it; the recurring meal
#: itself stays in ``schedule``. Ids whose day has passed are pruned.
SKIPPED_KEY = "skipped"

#: How many local days ahead the panel lists meals, and so how far ahead one
#: can be skipped. ``latest`` itself only ever reaches the end of tomorrow.
UPCOMING_DAYS = 7


def _meal_instances(feed: dict, now: float, days: int) -> list[dict]:
    """Every recurring meal still to fire in the next ``days`` local days.

    Each is ``{"id": "s_YYYYMMDD_SSSSS", "fire_at", "a1", "a2"}`` — the id the
    cloud gives that day's instance of the meal in ``latest[]``.
    """
    result = []
    cutoff = _local_midnight(now, days)
    for day_offset in range(days):
        day_start = _local_midnight(now, day_offset)
        noon = time.localtime(day_start + 43200)
        # PetKit weekday: Sunday=1 .. Saturday=7; tm_wday: Monday=0.
        pk_wd = (noon.tm_wday + 2) % 7 or 7
        date_str = time.strftime("%Y%m%d", noon)
        for group in feed.get("schedule") or []:
            if not isinstance(group, dict):
                continue
            days_on = str(group.get("re", "")).split(",")
            if str(pk_wd) not in (d.strip() for d in days_on):
                continue
            for item in group.get("it") or []:
                if not isinstance(item, dict):
                    continue
                t_secs = item.get("t", 0)
                fire = day_start + t_secs
                if not now < fire < cutoff:
                    continue
                result.append({
                    "id": f"s_{date_str}_{t_secs}",
                    "fire_at": fire,
                    "a1": item.get("a1", 0),
                    "a2": item.get("a2", 0),
                })
    return result


def _prune_skipped(feed: dict, now: float) -> set[str]:
    """The skipped ids still ahead of us; any from a past day are dropped."""
    skipped = feed.get(SKIPPED_KEY)
    if not isinstance(skipped, list):
        if SKIPPED_KEY in feed:
            feed.pop(SKIPPED_KEY)
        return set()
    today = time.strftime("%Y%m%d", time.localtime(now))
    keep = [s for s in skipped
            if isinstance(s, str) and s.startswith("s_") and s[2:10] >= today]
    if len(keep) != len(skipped):
        feed[SKIPPED_KEY] = keep
    return set(keep)


def _build_latest(feed: dict, now: float) -> list[dict]:
    """Compute ``latest[]``: every feed firing today or tomorrow, local days.

    Both kinds land here — ``s_`` instances of recurring meals and ``d_``
    deferred feeds — sorted by countdown. ``t`` is ``floor(fire - now)``,
    which is why the cloud's countdowns keep landing on :59.

    The two-day window is what 21 captures show: meals four days out never
    appeared, a deferred feed 27 hours out (tomorrow evening) always did. A
    recurring meal can therefore appear twice, once per day, when both days
    match its weekdays — no capture contradicts it and the device re-polls
    after the last entry anyway (``nextTick``).

    A meal instance listed under ``SKIPPED_KEY`` is left out. Expired deferred
    feeds and past skips are pruned from ``feed`` as a side effect.
    """
    cutoff = _local_midnight(now, 2)  # end of tomorrow
    skipped = _prune_skipped(feed, now)
    result = [
        {"id": m["id"], "t": int(m["fire_at"] - now), "a1": m["a1"], "a2": m["a2"]}
        for m in _meal_instances(feed, now, 2)
        if m["id"] not in skipped
    ]

    deferred = feed.get("deferred") or []
    remaining = []
    for d in deferred:
        fire_at = d.get("fire_at", 0)
        if fire_at <= now:
            continue
        remaining.append(d)
        if fire_at >= cutoff:
            continue  # kept for later, but not today-or-tomorrow yet
        result.append({
            "id": d.get("id", ""),
            "t": int(fire_at - now),
            "a1": d.get("a1", 0),
            "a2": d.get("a2", 0),
        })
    if len(remaining) != len(deferred):
        feed["deferred"] = remaining

    result.sort(key=lambda x: x["t"])
    return result


def _compute_next_tick(latest: list[dict]) -> int:
    """The cloud's rule, exact in all 21 captures: the LAST countdown, or the
    86340 constant when nothing is coming up."""
    if not latest:
        return _EMPTY_TICK
    return max(entry["t"] for entry in latest)


def feed_wire(feed: dict, now: float) -> dict:
    """The ``feed`` value a ``property.set`` carries — the cloud's push shape.

    ``schedule`` + ``latest`` + ``nextTick``, all three, because the
    firmware's ``pk_schmg_parse_schedule`` stalls at a missing ``latest``. One
    builder for every writer, so a skip or a one-off reaches the device in
    exactly the shape a schedule save does.
    """
    latest = _build_latest(feed, now)
    return {
        "schedule": [{"re": g.get("re", ""), "it": g.get("it", [])}
                     for g in feed.get("schedule") or [] if isinstance(g, dict)],
        "nextTick": _compute_next_tick(latest),
        "latest": latest,
    }


def upcoming_feeds(feed: dict, now: float, days: int = UPCOMING_DAYS) -> list[dict]:
    """Every feed coming up in the next ``days`` local days, soonest first.

    Recurring meals (``kind: "meal"``, with ``skipped``) and one-off feeds
    (``kind: "once"``) together — what the panel lists and lets you cancel.
    """
    skipped = _prune_skipped(feed, now)
    result = [{**m, "kind": "meal", "skipped": m["id"] in skipped}
              for m in _meal_instances(feed, now, days)]
    cutoff = _local_midnight(now, days)
    for d in feed.get("deferred") or []:
        fire_at = d.get("fire_at", 0) if isinstance(d, dict) else 0
        if now < fire_at < cutoff:
            result.append({"id": d.get("id", ""), "fire_at": fire_at,
                           "a1": d.get("a1", 0), "a2": d.get("a2", 0),
                           "kind": "once", "skipped": False})
    result.sort(key=lambda x: x["fire_at"])
    return result


def add_one_off(feed: dict, fire_at: float, a1: int, a2: int) -> dict | None:
    """Add a one-off feed at ``fire_at``; None if one is already set that minute.

    Its id is the cloud's ``d_YYYYMMDD_SSSSS`` for that local time — and two
    feeds in one minute would be one id twice in ``latest[]``.
    """
    lt = time.localtime(fire_at)
    feed_id = (f"d_{time.strftime('%Y%m%d', lt)}_"
               f"{lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec}")
    deferred = feed.setdefault("deferred", [])
    if any(isinstance(d, dict) and d.get("id") == feed_id for d in deferred):
        return None
    entry = {"id": feed_id, "a1": a1, "a2": a2, "fire_at": fire_at}
    deferred.append(entry)
    return entry


def cancel_one_off(feed: dict, feed_id: str) -> bool:
    """Remove one one-off feed; False if there was none with that id."""
    deferred = feed.get("deferred") or []
    remaining = [d for d in deferred if not (isinstance(d, dict) and d.get("id") == feed_id)]
    if len(remaining) == len(deferred):
        return False
    feed["deferred"] = remaining
    return True


def set_meal_skipped(feed: dict, meal_id: str, skip: bool, now: float) -> bool:
    """Skip (or restore) one day's instance of a recurring meal.

    Only an instance still to come may be skipped — anything else would sit in
    the list meaning nothing. Restoring accepts any id, so a skip can always be
    undone. Returns False when there was nothing to skip.
    """
    skipped = _prune_skipped(feed, now)
    if skip:
        if meal_id not in {m["id"] for m in _meal_instances(feed, now, UPCOMING_DAYS)}:
            return False
        skipped.add(meal_id)
    else:
        skipped.discard(meal_id)
    if skipped:
        feed[SKIPPED_KEY] = sorted(skipped)
    else:
        feed.pop(SKIPPED_KEY, None)
    return True


async def handle_feed_get(request: web.Request) -> web.Response:
    """Return the device's stored feeding schedule with live countdowns.

    Returns:
        ``{"result": {"schedule": [...], "nextTick": N, "latest": [...]}}``.
        Structure matches the real cloud's response 1:1.
    """
    device = request_device(request)

    if not device or not device.config.get("feed_schedule"):
        return web.json_response({
            "result": {
                "schedule": [_EMPTY_GROUP],
                "nextTick": _EMPTY_TICK,
                "latest": [],
            }
        })

    feed = device.config["feed_schedule"]
    if not isinstance(feed, dict):
        return web.json_response({"result": feed})

    if migrate_minute_schedule(feed):
        request.app["registry"].save()

    now = time.time()
    latest = _build_latest(feed, now)
    next_tick = _compute_next_tick(latest)

    for group in feed.get("schedule", []):
        if "it" in group:
            group["itemJsonString"] = json.dumps(group["it"], **_ITEM_JSON)

    return web.json_response({
        "result": {
            "schedule": feed.get("schedule", [_EMPTY_GROUP]),
            "nextTick": next_tick,
            "latest": latest,
        }
    })
