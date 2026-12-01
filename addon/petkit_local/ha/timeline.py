"""The Timeline as Home Assistant sees it: one sensor per device.

The panel's Timeline tab (`web/api/timeline.py`) is for HA admins only, since
the panel is. This sensor offers the same cards to every HA user, through the
same broker the rest of the entities use. Its state is when the newest card
happened. Its attributes hold the newest cards, compact enough that a markdown
card can loop over them.

Built from the same grouping as the panel (`events/sessions.py`) and the same
labels (`events/decode.py`), so a card reads the same in both places. Only the
card-level line is sent. The panel's sub-steps and Debug info stay there.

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
from petkit_local.events.sessions import filter_buckets, filter_counts

#: Cards kept. Enough for a day or two of a two-cat household, small enough
#: that a phone renders the card instantly.
MAX_SESSIONS = 20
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
    "drinking": "mdi:cup-water",
    "system": "mdi:cog-outline",
}

_STILL_ROLES = ("eventImage", "wasteCheck")
_CLIP_ROLES = ("dynamicVideo", "highLight")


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


def _relative(path: str | None, media_root: str) -> str | None:
    """A stored media path relative to the media root, with forward slashes.

    That is how HA's media browser names the file under its media folder.
    """
    if not path:
        return None
    try:
        rel = os.path.relpath(path, media_root)
    except ValueError:
        return None
    if rel.startswith(".."):
        return None
    return rel.replace(os.sep, "/")


def _pick(media: list[dict[str, Any]], roles: tuple[str, ...], media_root: str) -> str | None:
    """The first ready file of the first role that has one."""
    for role in roles:
        for m in media:
            if m.get("category") == role and m.get("status") == "ready":
                rel = _relative(m.get("media_path"), media_root)
                if rel:
                    return rel
    return None


def session_entry(session: dict[str, Any], pets: dict[int, dict[str, Any]],
                  device_type: str | None, media_root: str) -> dict[str, Any]:
    """One grouped session as the sensor attribute carries it.

    `ts` is epoch seconds, which a template formats with
    `timestamp_custom('%H:%M')` in HA's own timezone. `snapshot`/`clip` are
    media-root-relative paths, or None.
    """
    kind = session.get("event_kind")
    pet_id = session.get("pet_id")
    pet = pets.get(pet_id) if pet_id is not None else None
    media = session.get("media") or []
    return {
        "id": session.get("id"),
        "ts": session.get("display_ts") or session.get("ts"),
        "kind": kind,
        # The chips this card counts under (`events/sessions.py`), so a card
        # can filter like the panel without knowing the rules.
        "filters": filter_buckets(session),
        "tag": _tag(kind),
        "icon": KIND_ICON.get(kind or "", "mdi:information-outline"),
        "title": _title(session, device_type),
        "pet": pet.get("name") if pet else None,
        "by": session.get("attribution") if pet else None,
        "snapshot": _pick(media, _STILL_ROLES, media_root),
        "clip": _pick(media, _CLIP_ROLES, media_root),
    }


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
                   max_bytes: int = MAX_ATTR_BYTES) -> dict[str, Any]:
    """The sensor's state document from grouped sessions (newest first).

    Answers `{"latest": iso | None, "attributes": {"sessions": [...],
    "today": {...}}}`; `today` (see `today_summary`) is built from `today`, the
    grouped sessions of the current local day, which may be more than the
    newest cards. `latest` is the state of a timestamp sensor, so it is ISO
    with a zone.
    """
    summary = today_summary(today or [])
    entries = [session_entry(s, pets, device_type, media_root)
               for s in sessions[:max_sessions]]
    # Drop the oldest cards until the attributes fit. Measured as HA will
    # store them, so a long pet name cannot push the list over the limit.
    while entries and len(json.dumps({"sessions": entries, "today": summary})) > max_bytes:
        entries.pop()
    latest = None
    if entries and entries[0].get("ts"):
        latest = datetime.fromtimestamp(entries[0]["ts"], tz=timezone.utc).isoformat()
    return {"latest": latest, "attributes": {"sessions": entries, "today": summary}}
