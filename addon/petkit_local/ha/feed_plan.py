"""A feeder's coming week, as Home Assistant controls.

The panel's "Upcoming feeds" list, said in what HA's MQTT platforms can hold:

* `sensor` Next Feed -- when the next feed that will really happen fires, with
  every upcoming feed as its attributes, for dashboards and automations;
* `select` Upcoming Feed -- the coming week's feeds as options, the meal or
  one-off the two buttons act on;
* `button` Skip Feed / Restore Feed -- skip that day's instance of a meal (or
  cancel a one-off), and undo a skip;
* `time` One-off Feed Time + `button` Add One-off Feed -- a one-off at the next
  time that clock time comes round, with the Hopper 1/2 Portions the Feed
  button already uses.

HA has no date entity over MQTT, so the select is the only way to name a day.
Its options are the feeds themselves, which change as meals pass and as the
schedule is edited: the publisher re-announces it whenever they do
(`EntityDef.options_path`).

Nothing here talks to a device. It reads and edits `config["feed_schedule"]`
through `http/handlers/feed.py`; `ha/commands.py` turns each edit into the
`property.set{feed}` push.
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from petkit_local.devices.base import Device
from petkit_local.http.handlers.feed import (
    _local_midnight,
    add_one_off,
    cancel_one_off,
    set_meal_skipped,
    upcoming_feeds,
)
from petkit_local.utils.coerce import to_int

#: `config["local"]` fields: the feed the select names, and the one-off's time
#: of day in seconds since local midnight (the `time` platform's unit here).
CHOICE_FIELD = "feedChoice"
ONE_OFF_TIME_FIELD = "oneOffTime"

#: The one option shown when nothing is coming up. HA refuses a select with no
#: options at all, which would take the entity away instead of saying so.
NO_FEEDS = "No feeds coming up"

_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _feed(device: Device) -> dict | None:
    feed = device.config.get("feed_schedule")
    return feed if isinstance(feed, dict) else None


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def feed_label(f: dict) -> str:
    """`Fri 18 Dec 09:00`, marked when it is a one-off or skipped.

    Spelled out here rather than with `strftime("%a")`, whose names follow the
    container's locale: a label is an option HA matches exactly.
    """
    lt = time.localtime(f["fire_at"])
    label = (f"{_DAYS[lt.tm_wday]} {lt.tm_mday} {_MONTHS[lt.tm_mon - 1]} "
             f"{lt.tm_hour:02d}:{lt.tm_min:02d}")
    if f["kind"] == "once":
        return label + " (one-off)"
    if f["skipped"]:
        return label + " (skipped)"
    return label


def feed_plan_state(device: Device, now: float | None = None) -> dict[str, Any]:
    """The `feed_plan` block of the HA state document.

    `choice` is the stored pick while it is still coming up, else the next
    feed — so the select always shows something the buttons can act on.
    """
    now = time.time() if now is None else now
    feed = _feed(device)
    feeds = upcoming_feeds(feed, now) if feed else []
    ids = [f["id"] for f in feeds]
    choice = (device.config.get("local") or {}).get(CHOICE_FIELD)
    if choice not in ids:
        choice = ids[0] if ids else ""
    nxt = next((f for f in feeds if not f["skipped"]), None)
    return {
        "next": _iso(nxt["fire_at"]) if nxt else None,
        "upcoming": {"feeds": [
            {"time": _iso(f["fire_at"]),
             "kind": "one-off" if f["kind"] == "once" else "meal",
             "hopper_1": f["a1"], "hopper_2": f["a2"], "skipped": f["skipped"]}
            for f in feeds]},
        "choices": {"options": [feed_label(f) for f in feeds] or [NO_FEEDS],
                    "values": ids or [""]},
        "choice": choice,
    }


def choose(device: Device, label: str, now: float | None = None) -> str:
    """Store the feed HA's select picked, by its label. Returns its id.

    Raises ValueError for a label that names no upcoming feed (a stale option
    list, or a hand-published payload).
    """
    plan = feed_plan_state(device, now)
    options, values = plan["choices"]["options"], plan["choices"]["values"]
    if label not in options or not values[options.index(label)]:
        raise ValueError(f"no upcoming feed called {label!r}")
    feed_id = values[options.index(label)]
    device.config.setdefault("local", {})[CHOICE_FIELD] = feed_id
    return feed_id


def skip_chosen(device: Device, now: float | None = None) -> str:
    """Skip the chosen meal, or cancel the chosen one-off. Returns its id."""
    now = time.time() if now is None else now
    feed, choice = _feed(device), feed_plan_state(device, now)["choice"]
    if not feed or not choice:
        raise ValueError("no feed coming up")
    if choice.startswith("d_"):
        cancel_one_off(feed, choice)
    elif not set_meal_skipped(feed, choice, True, now):
        raise ValueError(f"{choice} is not a meal still to come")
    return choice


def restore_chosen(device: Device, now: float | None = None) -> str:
    """Undo a skip of the chosen meal. Returns its id."""
    now = time.time() if now is None else now
    feed, choice = _feed(device), feed_plan_state(device, now)["choice"]
    if not feed or not choice.startswith("s_"):
        raise ValueError("the chosen feed is not a skippable meal")
    set_meal_skipped(feed, choice, False, now)
    return choice


def add_one_off_at_set_time(device: Device, a1: int, a2: int,
                            now: float | None = None) -> dict:
    """Add a one-off at the next time the One-off Feed Time comes round.

    Today if that time is still ahead, otherwise tomorrow — counted from local
    midnight the way `_meal_instances` places a meal, so both land on the same
    clock.
    """
    now = time.time() if now is None else now
    secs = to_int((device.config.get("local") or {}).get(ONE_OFF_TIME_FIELD), None)
    if secs is None or not 0 <= secs < 86400:
        raise ValueError("set the One-off Feed Time first")
    if a1 <= 0 and a2 <= 0:
        raise ValueError("both hoppers are set to 0 portions")
    fire_at = _local_midnight(now, 0) + secs
    if fire_at <= now:
        fire_at = _local_midnight(now, 1) + secs
    feed = device.config.setdefault("feed_schedule", {
        "schedule": [{"re": "1,2,3,4,5,6,7", "it": [], "itemJsonString": "[]"}],
    })
    entry = add_one_off(feed, fire_at, a1, a2)
    if entry is None:
        raise ValueError("a one-off is already set at that time")
    device.config.setdefault("local", {})[CHOICE_FIELD] = entry["id"]
    return entry
