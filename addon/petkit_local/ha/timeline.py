"""The Timeline as Home Assistant sees it: one sensor per device.

The panel's Timeline tab (`web/api/timeline.py`) is for HA admins only, since
the panel is. This sensor offers the same cards to every HA user, through the
same broker the rest of the entities use. Its state is when the newest card
happened. Its attributes hold the newest cards, compact enough that a markdown
card can loop over them.

Built from the same grouping as the panel (`events/sessions.py`) and the same
labels (`events/decode.py`) and media rules (`media/slots.py`), so a card reads
the same in both places: its line, its sub-steps (the cleaning after a visit)
and every recording and photo it can open. Debug info stays in the panel.

Media paths are relative to the media root, minus the device folder they all
share, which is sent once as the `dir` attribute.

HA's recorder refuses to store attributes over 16 KiB and logs a warning on
every state change that exceeds it, so the list is capped by size as well as by
count (`MAX_ATTR_BYTES`).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

from petkit_local.events import codes, decode
from petkit_local.events.sessions import filter_buckets, filter_counts, matches_filter
from petkit_local.media.slots import has_media, session_media_slots

#: Cards kept. Enough for a day or two of a two-cat household, small enough
#: that a phone renders the card instantly.
MAX_SESSIONS = 20

#: The command suffix petkit-card publishes a "who was this?" correction on:
#: `petkit-local/{device_id}/cmd/timeline_pet` (`HAPublisher.apply_pet_command`).
PET_COMMAND = "timeline_pet"

#: petkit-card asks for a page of one day's cards on
#: `petkit-local/{device_id}/cmd/timeline_page` (`HAPublisher.publish_timeline_page`)
#: and reads the answer off the `timeline_page` sensor, which carries that one
#: page. The Timeline sensor holds only the newest cards; this is how a card
#: scrolls through a whole day, or opens another one.
PAGE_COMMAND = "timeline_page"
PAGE_TOPIC = "timeline_page"

#: The same two requests, arriving as a write to a `text` entity
#: (`ha/entities/events.py::TIMELINE_REQUEST_ENTITIES`). `mqtt.publish` is an
#: admin-only action in Home Assistant, so a card that published the commands
#: itself worked for the owner and answered "Unauthorized" to everyone else in
#: the household. `text.set_value` is open to any user, and HA turns it into a
#: publish on the entity's command topic, which ends up here all the same.
PET_REQUEST = "timeline_pet_request"
PAGE_REQUEST = "timeline_page_request"
#: petkit-card asking for a camera's stream ahead of the live view
#: (`HAPublisher.apply_stream_command`).
STREAM_REQUEST = "stream_request"
#: Below HA's 16 KiB attribute limit, with room for the JSON around the list.
MAX_ATTR_BYTES = 12_000

#: Same words as the panel's kind pill (`web/static/js/timeline.js::KIND_TAG`).
KIND_TAG = {
    "toilet_visit": "Toilet",
    "pet": "Appeared",
    "motion": "Motion",
    "cleaning": "Cleaning",
    "error": "Alert",
    "feeding": "Feeding",
    "eating": "Eating",
    "drinking": "Drinking",
    "system": "System",
}

#: An mdi icon per kind, so a markdown card can draw `<ha-icon>` without its
#: own lookup table.
KIND_ICON = {
    "toilet_visit": "mdi:cat",
    "pet": "mdi:paw",
    "motion": "mdi:motion-sensor",
    "cleaning": "mdi:broom",
    "error": "mdi:alert-circle-outline",
    "feeding": "mdi:food-drumstick",
    "eating": "mdi:cat",
    "drinking": "mdi:cup-water",
    "system": "mdi:cog-outline",
}

def _tag(kind: str | None) -> str:
    return KIND_TAG.get(kind or "", (kind or "event").replace("_", " ").capitalize())


def _facts(session: dict[str, Any]) -> list[str]:
    """The card's facts, worded like the panel's: duration, weight, decoded bits."""
    facts: list[str] = []
    if session.get("kind") == "visit":
        if session.get("duration_sec") is not None:
            facts.append(f"spent {round(session['duration_sec'])}s")
        if session.get("weight") is not None:
            facts.append(f"weighed {session['weight'] / 1000:.2f} kg")
    facts.extend(str(b) for b in decode.summary_bits(session.get("event_type"),
                                                     session.get("content") or {}))
    return facts


def _title(session: dict[str, Any], device_type: str | None) -> str:
    """One line, like the panel card's head (minus the pill and the pet)."""
    facts = _facts(session)
    if session.get("kind") == "visit":
        return " · ".join(facts) or "toilet visit"
    label = decode.event_label(session.get("event_type"), session.get("content") or {},
                               device_type, session.get("state")) \
        or _tag(session.get("event_kind"))
    return " · ".join([label, *facts])


def _slash(rel: str | None) -> str | None:
    """A media-root-relative path as HA's media browser names it: forward
    slashes, and never one that climbs out of the media root."""
    if not rel or rel.startswith(".."):
        return None
    return rel.replace(os.sep, "/")


def media_entry(rows: list[dict[str, Any]], media_root: str,
                now: float | None = None) -> dict[str, Any] | None:
    """What a card can open, by the same rules as the panel (`media/slots.py`).

    `still` (poster, else the first waste photo), `clip` (the ~4 s highlight),
    `full` (the stitched playback), `lapse` (the timelapse), `waste` and
    `health` (photo galleries), and `wait: true` while the playback is still
    being stitched. Only the keys that have something are present; None when
    there is nothing to show at all.
    """
    slots = session_media_slots(rows, media_root, now=now)
    if not has_media(slots):
        return None
    out: dict[str, Any] = {}
    for key, slot in (("still", "snapshot_url"), ("clip", "highlight_url"),
                      ("full", "playback_url"), ("lapse", "preview_url")):
        rel = _slash(slots.get(slot))
        if rel:
            out[key] = rel
    for key in ("waste", "health"):
        rels = [r for r in (_slash(x) for x in slots.get(key) or []) if r]
        if rels:
            out[key] = rels
    if slots.get("video_pending"):
        out["wait"] = True
    return out or None


def _steps(session: dict[str, Any], device_type: str | None, media_root: str,
           now: float | None) -> list[dict[str, Any]]:
    """The card's sub-lines: "Cleaning - work started", "Auto cleaning
    completed", each with its own media (the cleaning's clip and waste photos
    belong to the cleaning, not to the visit).

    The low-level steps the panel folds behind "show N more steps" are left
    out, unless one of them is the line holding an episode's media.
    """
    steps = []
    for e in session.get("sub_events") or []:
        media = media_entry(e.get("media") or [], media_root, now)
        if e.get("detail") and media is None:
            continue
        step: dict[str, Any] = {
            "ts": e.get("ts"),
            "label": decode.event_label(e.get("event_type"), e.get("content") or {},
                                        device_type, e.get("state")),
        }
        if media:
            step["m"] = media
        steps.append(step)
    return steps


def session_entry(session: dict[str, Any], pets: dict[int, dict[str, Any]],
                  device_type: str | None, media_root: str,
                  now: float | None = None) -> dict[str, Any]:
    """One grouped session as the sensor attribute carries it.

    `ts` is epoch seconds. `m` is the card's own media (`media_entry`) and
    `steps` its sub-lines (`_steps`); both are left out when empty, because
    every byte counts against HA's attribute limit.
    """
    kind = session.get("event_kind")
    pet_id = session.get("pet_id")
    pet = pets.get(pet_id) if pet_id is not None else None
    co_id = session.get("co_pet_id")
    co = pets.get(co_id) if pet and co_id is not None else None
    entry: dict[str, Any] = {
        "id": session.get("id"),
        "ts": session.get("display_ts") or session.get("ts"),
        "kind": kind,
        # The chips this card counts under (`events/sessions.py`), so a card
        # can filter like the panel without knowing the rules.
        "filters": filter_buckets(session),
        "tag": _tag(kind),
        "icon": KIND_ICON.get(kind or "", "mdi:information-outline"),
        "title": _title(session, device_type),
        # Both names when two cats were in the box together.
        "pet": " & ".join(p["name"] for p in (pet, co) if p) if pet else None,
        "by": session.get("attribution") if pet else None,
    }
    # Who the card is on now, for the card's "who was this?" picker. Visits
    # only, like the panel's picker; `[]` when nobody.
    if kind == codes.KIND_TOILET:
        entry["pids"] = [p["id"] for p in (pet, co) if p]
    media = media_entry(session.get("media") or [], media_root, now)
    if media:
        entry["m"] = media
    steps = _steps(session, device_type, media_root, now)
    if steps:
        entry["steps"] = steps
    return entry


def today_summary(sessions: list[dict[str, Any]]) -> dict[str, Any]:
    """The app's "Today's" numbers from today's grouped sessions.

    `counts` are the panel's chip counts; `visits` and `avg_duration`
    (seconds, None without a timed visit) are the app's "N time Toileting"
    and "AVG Duration".
    """
    visits = [s for s in sessions if s.get("event_kind") == codes.KIND_TOILET]
    timed = [s["duration_sec"] for s in visits if s.get("duration_sec") is not None]
    return {
        "counts": filter_counts(sessions),
        "visits": len(visits),
        "avg_duration": round(sum(timed) / len(timed)) if timed else None,
    }


def build_timeline(sessions: list[dict[str, Any]], pets: dict[int, dict[str, Any]],
                   device_type: str | None, media_root: str,
                   today: list[dict[str, Any]] | None = None,
                   max_sessions: int = MAX_SESSIONS,
                   max_bytes: int = MAX_ATTR_BYTES,
                   now: float | None = None) -> dict[str, Any]:
    """The sensor's state document from grouped sessions (newest first).

    Answers `{"latest": iso | None, "attributes": {"dir": str,
    "sessions": [...], "today": {...}}}`; `today` (see `today_summary`) is built from `today`, the
    grouped sessions of the current local day, which may be more than the
    newest cards. `latest` is the state of a timestamp sensor, so it is ISO
    with a zone.
    """
    summary = today_summary(today or [])
    entries = [session_entry(s, pets, device_type, media_root, now)
               for s in sessions[:max_sessions]]
    folder = _strip_folder(entries)
    attrs = {"dir": folder, "sessions": entries, "today": summary}
    # Drop the oldest cards until the attributes fit. Measured as HA will
    # store them, so a long pet name cannot push the list over the limit.
    while entries and len(json.dumps(attrs)) > max_bytes:
        entries.pop()
    latest = None
    if entries and entries[0].get("ts"):
        latest = datetime.fromtimestamp(entries[0]["ts"], tz=timezone.utc).isoformat()
    return {"latest": latest, "attributes": attrs}


def build_page(day_sessions: list[dict[str, Any]], pets: dict[int, dict[str, Any]],
               device_type: str | None, media_root: str, *, req: str, date: str,
               before: float | None = None, filt: str = "all",
               max_bytes: int = MAX_ATTR_BYTES,
               now: float | None = None) -> dict[str, Any]:
    """One page of a day's cards, for the `timeline_page` sensor.

    `day_sessions` is the whole local day, grouped, newest first. The page is
    the cards older than `before` (all of them when None) that `filt` keeps,
    as many as fit `max_bytes`, so a page is never refused by the recorder.
    `before` is a timestamp rather than an offset, so cards arriving at the
    top of today while someone scrolls do not shift the next page.

    The state is `req`, the card's own request id: every answer is a new
    state, and a card can tell its answer from another viewer's.
    """
    def _ts(s: dict[str, Any]) -> float:
        return s.get("display_ts") or s.get("ts") or 0

    rest = [s for s in day_sessions
            if (before is None or _ts(s) < before) and matches_filter(s, filt)]
    attrs: dict[str, Any] = {"req": req, "date": date, "filter": filt, "dir": "",
                             "sessions": [], "more": False,
                             "counts": filter_counts(day_sessions),
                             "summary": today_summary(day_sessions)}
    entries: list[dict[str, Any]] = []
    for s in rest:
        entries.append(session_entry(s, pets, device_type, media_root, now))
        # Measured with the folder cut, as it will be sent.
        trial = json.loads(json.dumps(entries))
        size = len(json.dumps(dict(attrs, dir=_strip_folder(trial), sessions=trial)))
        if size > max_bytes and len(entries) > 1:
            entries.pop()
            break
    attrs["dir"] = _strip_folder(entries)
    attrs["sessions"] = entries
    attrs["more"] = len(entries) < len(rest)
    return {"req": req, "attributes": attrs}


def _media_dicts(entries: list[dict[str, Any]]):
    """Every media dict in the cards and their steps."""
    for e in entries:
        if e.get("m"):
            yield e["m"]
        for step in e.get("steps") or []:
            if step.get("m"):
                yield step["m"]


def _strip_folder(entries: list[dict[str, Any]]) -> str:
    """Cut the device folder every path starts with, and return it.

    One device's files all live under its own folder (`media/layout.py`), so
    the ~30 characters of "Purobot Ultra (T6 30005690)/" repeated on every
    path are pure overhead against the attribute limit. Only cut when EVERY
    path shares it, so a card can always rebuild a path as `dir/path`.
    """
    paths: list[str] = []
    for m in _media_dicts(entries):
        for v in m.values():
            if isinstance(v, str):
                paths.append(v)
            elif isinstance(v, list):
                paths.extend(v)
    if not paths or "/" not in paths[0]:
        return ""
    first = paths[0].split("/", 1)[0]
    if not all(p.startswith(first + "/") for p in paths):
        return ""
    cut = len(first) + 1
    for m in _media_dicts(entries):
        for k, v in m.items():
            if isinstance(v, str):
                m[k] = v[cut:]
            elif isinstance(v, list):
                m[k] = [p[cut:] for p in v]
    return first
