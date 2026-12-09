"""PetRegistry — pet CRUD backed by EventStore's `pets`/`pet_faces` tables,
face-photo hosting for on-device facial recognition, and the dev_discern_pic
payload builder.

The panel calls these photos **mugshots**; this package and the schema call
them faces (`pet_faces`, `add_face`, `/faces/{filename}`). Same thing — the
short user-facing word and the identifier that predates it.

The device's NPU runs recognition locally; we host the reference photos
(`dev_discern_pic`) and read the result back out of an event's
`content.score_info[].id`. That id is the one we handed out — the firmware
copies it verbatim from the outer list entry (`get_update_face_score_info`) —
so no id-mapping protocol exists for a device we configured. `resolve_pet_ref`
covers the one case where it does not hold: a box still matching against faces
cached from PetKit's cloud reports that cloud's id until it re-syncs.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from petkit_local.events import codes
from petkit_local.events.normalize import _as_dict
from petkit_local.events.models import ATTR_FACE, ATTR_MANUAL, ATTR_WEIGHT
from petkit_local.media.transcode import normalize_face_photo
from petkit_local.utils.coerce import to_float, to_int
from petkit_local.utils.paths import UnsafePathError, safe_join, sanitize_filename

if TYPE_CHECKING:
    from petkit_local.events.store import EventStore

log = logging.getLogger(__name__)

#: How far (grams) a visit's weight may be from a pet's reference and still be
#: theirs, when the pet sets no tolerance of its own. ±300 g separates the
#: 4.6 kg and 3.9 kg cats this was tuned for with a 100 g no-man's land.
DEFAULT_WEIGHT_TOLERANCE_G = 300.0

#: A cat's learned weight is the average of her weighings over this span,
#: ending at her newest one. Three days evens out sandy paws and a full
#: bladder without hiding a real trend for long.
WEIGHT_WINDOW_S = 3 * 86400

#: How far back `relearn_weights` reads a cat's visits.
RELEARN_WINDOW_S = 90 * 86400

#: Visits needed before a cat's history, rather than its configured weight, is
#: where `relearn_weights` starts. The median of five already ignores two odd
#: weighings.
RELEARN_MIN_VISITS = 5


def visit_weight(row: dict) -> float | None:
    """The pet weight (grams) a TOILET report carries, else None.

    Only a toilet visit weighs the cat; a pet-appeared episode has no weight
    and a 0 is the scale saying it measured nothing.
    """
    if row.get("event_kind") != codes.KIND_TOILET:
        return None
    content = _as_dict(row.get("content_json"))
    weight = to_float(content.get("pet_weight", content.get("petWeight")), None)
    return weight if weight is not None and weight > 0 else None


def weight_tolerance(pet: dict) -> float:
    """How far (grams) a weighing may be from the pet's reference and be theirs."""
    tolerance = to_float(pet.get("weight_tolerance"), None)
    return DEFAULT_WEIGHT_TOLERANCE_G if tolerance is None or tolerance < 0 else tolerance


def plausible(ref: float | None, weight: float, tolerance: float) -> bool:
    """Whether a weighing can be this cat's. One further than `tolerance` from
    her reference is not -- two cats on the scale at once read as one 8 kg
    cat -- and is discarded rather than averaged in. Everything passes while
    she has no reference yet."""
    return weight > 0 and (ref is None or abs(weight - ref) <= tolerance)


def average_weight(readings: list[tuple[float, float]], ref: float | None,
                   tolerance: float) -> float | None:
    """The mean of the plausible weighings among `(ts, grams)` in the
    `WEIGHT_WINDOW_S` ending at the newest one, or None when there are none.

    The window ends at the newest weighing, not at now: a cat that has not
    been weighed for a few days keeps the weight she had, rather than none.
    No step limit: once the odd weighings are out, the average is the cat's
    weight, however much it moved.
    """
    if not readings:
        return None
    end = max(ts for ts, _ in readings)
    kept = [w for ts, w in readings
            if ts >= end - WEIGHT_WINDOW_S and plausible(ref, w, tolerance)]
    return sum(kept) / len(kept) if kept else None


def _weighings(rows: list[dict]) -> list[tuple[float, float]]:
    """`(ts, grams)` of the weighed reports among `rows`."""
    out = []
    for row in rows:
        w = visit_weight(row)
        ts = to_float(row.get("ts"), None)
        if w is not None and ts is not None:
            out.append((ts, w))
    return out


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def reference_weight(pet: dict) -> float | None:
    """What a pet is expected to weigh (grams): learned, else configured."""
    for key in ("learned_weight", "weight"):
        value = to_float(pet.get(key), None)
        if value is not None and value > 0:
            return value
    return None

# The generated name is substituted into the URL the device is handed
# (`http://{host}/faces/{name}` in discern_pic_payload), which is built WITHOUT
# percent-encoding. sanitize_filename's blacklist is right for media paths but
# lets spaces, quotes and `!` through, and those would break that URL — so a
# whitelist runs first and sanitize_filename then does what only it does:
# strip control characters, collapse `..` runs and cap the length.
_NON_URL_SAFE = re.compile(r'[^A-Za-z0-9_.-]')

# Capped per component, not on the composed name: `pet_{id}_face_` + 64 + "."
# + 8 stays well inside utils.paths.MAX_FILENAME_LENGTH, so a long face_id can
# never squeeze out the extension.
_MAX_FACE_ID_LENGTH = 64
_MAX_EXT_LENGTH = 8


def _safe_photo_filename(pet_id: int, face_id: str | int, ext: str = "jpg") -> str:
    """Build the stored/served filename for a pet's reference face photo.

    `face_id` is our own `pet_faces.id` today, but it ends up both as a path
    under the faces directory and as a URL path segment, so it is still reduced
    to a single component that can neither traverse (no separators, no `..`)
    nor create a hidden file (no leading dot) — the sanitising is what makes it
    safe to widen the source of that value later.

    It also ends up inside a SHELL COMMAND on the device. Observed on a T5
    (fw 943): `get_face_picture_by_url` fetches each photo with

        sh -c "wget -T 10 -O /tmp/pet_face_pic.jpg -c <our url>"

    so the whitelist below — alphanumerics, `_`, `.`, `-` only — is what stands
    between this filename and command injection on the device, not merely a
    tidy URL. Do not relax it.
    """
    safe_face_id = sanitize_filename(
        _NON_URL_SAFE.sub("-", str(face_id)),
        fallback="0",
        max_length=_MAX_FACE_ID_LENGTH,
    )
    safe_ext = sanitize_filename(
        _NON_URL_SAFE.sub("", str(ext).lstrip(".")),
        fallback="jpg",
        max_length=_MAX_EXT_LENGTH,
    )
    return f"pet_{pet_id}_face_{safe_face_id}.{safe_ext}"


# A face photo is hundreds of KB, so this is real blocking I/O on a loop that is
# also answering devices — the caller hands it to `asyncio.to_thread`.
def _write_photo(path: str, data: bytes) -> None:
    """Write a whole face photo (blocking — call via a thread)."""
    with open(path, "wb") as f:
        f.write(data)


#: How many reference photos one imported pet may bring across. The same cap
#: `add_face` enforces, applied before the download rather than after, so a
#: reply claiming a hundred faces costs a hundred fetches to discover that.
MAX_CLOUD_FACES = 10


def cloud_pets(payload: Any, device_id: int) -> list[dict[str, Any]]:
    """The pets a proxied `dev_discern_pic` reply describes.

    That reply is the account's recognition set for one device: which animals
    it should match against, and where their reference photos are. It already
    passes through us untouched — the cloud's pets reaching the device is what
    proxy mode MEANS — and we read it for the same reason the device does.

    Args:
        payload: The decoded upstream JSON body.
        device_id: The device whose request this answered.

    Returns:
        `[{"pet_ref", "link_with", "faces": [{"id", "url"}]}]`. `pet_ref` is
        PetKit's OWN pet id, deliberately not called `pet_id`: it is a foreign
        identity until somebody binds it (`resolve_pet_ref`), and a box still
        matching against cloud-cached faces is already reporting it.

        There is no name here. The device-facing payload carries ids and URLs
        and nothing else — a pet's name lives in the account API, which no
        device ever asks for — so an imported pet arrives unnamed rather than
        with one invented for it.
    """
    if not isinstance(payload, dict):
        return []
    entries = (payload.get("result") or {}).get("list") \
        if isinstance(payload.get("result"), dict) else None
    if not isinstance(entries, list):
        return []

    found = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        pet_ref = to_int(entry.get("id"), 0) or 0
        if pet_ref <= 0:
            continue
        faces = []
        for face in (entry.get("discern") or [])[:MAX_CLOUD_FACES]:
            if not isinstance(face, dict):
                continue
            url = str(face.get("url", ""))
            # http/https only. The bytes end up on disk as a JPEG and are never
            # echoed back, so the exposure is narrow — but `file:` and friends
            # have no business being followed from a network-supplied field.
            if urlparse(url).scheme not in ("http", "https"):
                continue
            faces.append({"id": to_int(face.get("id"), 0) or 0, "url": url})
        if faces:
            found.append({"pet_ref": pet_ref, "link_with": device_id, "faces": faces})
    return found


class PetRegistry:
    """The pets known to this add-on, and their reference face photos.

    A thin, typed facade over `EventStore`'s `pets`/`pet_faces` tables plus the
    one piece of state SQL cannot hold: the JPEGs on disk under `faces_dir`.
    The two are kept consistent here — `add_face` writes the file and the row
    together, `delete_face` and `delete` remove both.

    Invariant a reader must know: a pet row's `id` is the SAME id the device
    reports back in `content.score_info[].id`, because it is the id we hand it
    in `discern_pic_payload`. `resolve_pet_ref` is the only mapping, and it
    exists purely for identities we did NOT hand out.
    """

    def __init__(self, store: EventStore, faces_dir: str) -> None:
        """Bind to the store and make `faces_dir` exist.

        Created eagerly because `add_face` writes straight into it —
        it resolves a filename with `safe_join` and opens it, with no
        `makedirs` of its own, so on a fresh install the very first upload
        would otherwise fail.
        """
        self._store = store
        self._faces_dir = faces_dir
        os.makedirs(faces_dir, exist_ok=True)

    # --- CRUD ---------------------------------------------------------

    async def create(self, name: str, device_ids: list[int] | None = None,
                     weight: float | None = None) -> dict:
        """Insert a pet and return the stored row (including its new `id`)."""
        pid = await self._store.upsert_pet({
            "name": name, "device_ids_json": device_ids or [], "weight": weight,
        })
        return await self._store.get_pet(pid)

    async def update(self, pet_id: int, **fields: Any) -> dict | None:
        """Patch the named columns, returning the updated row or None if
        `pet_id` doesn't exist. Unknown keys are dropped by the store."""
        if await self._store.get_pet(pet_id) is None:
            return None
        if fields:
            await self._store.upsert_pet(fields, pet_id=pet_id)
        return await self._store.get_pet(pet_id)

    async def delete(self, pet_id: int) -> bool:
        """Delete a pet and every face photo it owns. False if it didn't exist.

        The files are unlinked first and best-effort: one that is already gone
        (or on a read-only mount) must not leave the rows behind, since the
        rows are what the panel and `discern_pic_payload` actually read.
        """
        pet = await self._store.get_pet(pet_id)
        if pet is None:
            return False
        for face in await self._store.pet_faces(pet_id):
            if face.get("photo_path"):
                try:
                    os.remove(face["photo_path"])
                except OSError:
                    pass
        await self._store.delete_pet(pet_id)
        return True

    async def get(self, pet_id: int) -> dict | None:
        """One pet row, or None if `pet_id` is unknown.

        Row shape (the `pets` table verbatim, see events/models.py::Pet)::

            {id, name, device_ids_json, face_id, photo_path, weight, created_at}

        `device_ids_json` comes back as the raw JSON **string** the column
        stores, not the list that `create`/`update` accept — the store only
        encodes on the way in.
        """
        return await self._store.get_pet(pet_id)

    async def all(self) -> list[dict]:
        """Every pet, ordered by `id`. Rows have the shape `get` documents."""
        return await self._store.all_pets()

    async def for_device(self, device_id: int) -> list[dict]:
        """The pets assigned to one device (its `device_ids_json` membership)."""
        return await self._store.pets_for_device(device_id)

    # --- face photos ----------------------------------------------------

    async def faces(self, pet_id: int) -> list[dict]:
        """One pet's reference photos: `[{id, pet_id, photo_path, created_at}]`.

        `id` is the value the device is handed as `discern[].id` and echoes
        back in the state report's `discernPic` array.
        """
        return await self._store.pet_faces(pet_id)

    async def face(self, face_id: int) -> dict | None:
        """One face row by id, or None."""
        return await self._store.get_pet_face(face_id)

    async def add_face(self, pet_id: int, data: bytes) -> dict | None:
        """Validate via JPEG magic bytes, store under `{faces_dir}/`, register.

        Returns the new face row, or None if `pet_id` doesn't exist, `data`
        isn't a real JPEG (`dev_discern_pic` only ever serves JPEGs), the pet
        already holds `MAX_FACES_PER_PET`, or the path check refuses.

        The image is normalised to the size the NPU is fed — every reference
        photo PetKit's cloud served was a 224x224 face crop, never a plain
        snapshot — so an ordinary phone photo becomes the same kind of input
        the recogniser was tuned against. One already at that size is stored
        byte-for-byte.

        The id is allocated by the store BEFORE the file is written, because
        it is part of the filename — see `_safe_photo_filename`.
        """
        if await self._store.get_pet(pet_id) is None:
            return None
        if data[:3] != b"\xff\xd8\xff":
            return None
        data = await normalize_face_photo(data)

        face_id = await self._store.add_pet_face(pet_id, "")
        if face_id is None:
            return None

        filename = _safe_photo_filename(pet_id, face_id)
        # _safe_photo_filename already yields a single component; re-checking
        # the resolved target against the root is what actually proves the
        # write lands inside the faces directory, symlinks included.
        try:
            path = safe_join(self._faces_dir, filename)
        except UnsafePathError:
            log.warning("Refusing to write a face photo outside %s (face_id=%r)",
                        self._faces_dir, face_id)
            await self._store.delete_pet_face(face_id)
            return None
        try:
            await asyncio.to_thread(_write_photo, path, data)
        except OSError:
            # Never leave a row pointing at a file that isn't there: the device
            # would be told to fetch a URL that 404s and would retry forever.
            # Swallowed rather than raised because this method documents "or
            # None", and a full disk should reach the panel as an error message
            # rather than a 500 with a traceback.
            log.warning("Could not write a face photo for pet %s", pet_id, exc_info=True)
            await self._store.delete_pet_face(face_id)
            return None
        await self._store.update_pet_face_path(face_id, path)
        return await self._store.get_pet_face(face_id)

    async def delete_face(self, face_id: int) -> bool:
        """Drop one reference photo and its file. False if it didn't exist.

        The device keeps the extracted features in `/system/feature.bin` until
        its next `dev_discern_pic` poll, so recognition does not stop the
        instant this returns.
        """
        face = await self._store.get_pet_face(face_id)
        if face is None:
            return False
        if face.get("photo_path"):
            try:
                os.remove(face["photo_path"])
            except OSError:
                pass
        await self._store.delete_pet_face(face_id)
        return True

    # --- device-facing payloads ------------------------------------------

    async def discern_pic_payload(self, device_id: int, api_host: str) -> dict:
        """`dev_discern_pic` response: the face photos this device should
        recognize against, one entry per pet assigned to it.

        Shape taken from the real PetKit cloud (captured 2026-07-27), NOT from
        the firmware error strings this once guessed at::

            {"result": {"list": [{"id": <pet>, "discern": [{"id": <face>, "url": …}]}]}}

        Both ids are INTEGERS — the firmware reads the outer one with `%d` and
        the inner with `%lld`. The cloud sends no `area` key inside a list
        entry even though the parser has a "not find area" log string for one;
        we follow the cloud, since a configuration that demonstrably works
        outranks a log line. If a device ever ignores this payload, that
        omission is the first thing to try adding back.
        """
        entries = []
        for pet in await self.for_device(device_id):
            discern = [
                {"id": f["id"], "url": f"http://{api_host}/faces/{os.path.basename(f['photo_path'])}"}
                for f in await self.faces(pet["id"]) if f.get("photo_path")
            ]
            if discern:
                entries.append({"id": pet["id"], "discern": discern})
        return {"result": {"list": entries}}

    # --- ingestion hooks --------------------------------------------------

    async def resolve_pet_ref(self, pet_ref: int | None) -> int | None:
        """Map an identity the device reported to one of our pet rows.

        Normally the identity IS our `pets.id`, because that is what
        `discern_pic_payload` handed the device. The alias path exists for the
        other case: a box still carrying faces cached from PetKit's cloud keeps
        reporting that cloud's id (`101392625` on this household's device), and
        the user binds it explicitly via `device_pet_ids_json`.

        Returns None for an unknown id, which is what keeps `events.pet_id`
        honest — writing an unresolvable id there would fabricate an HA pet
        device for a row that does not exist.
        """
        if pet_ref is None:
            return None
        for pet in await self.all():
            if pet["id"] == pet_ref:
                return pet["id"]
            try:
                aliases = json.loads(pet.get("device_pet_ids_json") or "[]")
            except (json.JSONDecodeError, TypeError):
                aliases = []
            if pet_ref in aliases:
                return pet["id"]
        return None

    # --- attribution ----------------------------------------------------------

    async def attribute(self, row: dict) -> None:
        """Decide `row["pet_id"]` and `row["attribution"]` before it is stored.

        In order, first answer wins:

        1. The stored row is a user correction (`manual`) — a device retrying
           a report must not undo it.
        2. The device recognised a face we can resolve (`face`) — unless the
           visit's weighing rules that cat out and fits exactly one other
           (`weight_overrules`).
        3. A weighed toilet report whose session already has a certain
           identity — the recognition result is often a SEPARATE report of the
           same visit and may arrive first — inherits it, on the same
           condition.
        4. A weighed toilet report matching exactly one pet's reference weight
           (`weight`). Ambiguous or out-of-range stays unattributed: a wrong
           name is worse than no name.

        Steps 3 and 4 only ever touch the report carrying `pet_weight`, so
        neither changes how many rows `pet_visit_stats` counts per visit.
        """
        existing = await self._store.get_event_by_uid(row.get("event_uid"))
        if existing and existing.get("attribution") == ATTR_MANUAL:
            row["pet_id"], row["attribution"] = existing.get("pet_id"), ATTR_MANUAL
            row["co_pet_id"] = existing.get("co_pet_id")
            return
        # Only a manual correction names a second cat; nothing below does.
        row["co_pet_id"] = None
        device_id = row.get("device_id")
        weight = visit_weight(row)

        pet_id = await self.resolve_pet_ref(row.get("pet_ref"))
        if pet_id is not None:
            weights = [weight] if weight is not None else await self._session_weights(row)
            other = None
            for w in weights:
                other = await self.weight_overrules(pet_id, w, device_id)
                if other is not None:
                    break
            if other is None:
                row["pet_id"], row["attribution"] = pet_id, ATTR_FACE
                return
            log.info("Event %s: the camera named pet %s but the scale says pet %s",
                     row.get("event_uid"), pet_id, other)
            # Only the weighed report is ever named by weight.
            row["pet_id"], row["attribution"] = (
                (other, ATTR_WEIGHT) if weight is not None else (None, None))
            return
        row["pet_id"], row["attribution"] = None, None

        if weight is None:
            return
        known = await self._store.session_attribution(device_id, row.get("related_event"))
        if known is not None:
            known_pet, known_how, _ = known
            if (known_how == ATTR_MANUAL or known_pet is None
                    or await self.weight_overrules(known_pet, weight, device_id) is None):
                row["pet_id"], row["attribution"], row["co_pet_id"] = known
                return
        match = await self.match_weight(weight, device_id)
        if match is not None:
            row["pet_id"], row["attribution"] = match, ATTR_WEIGHT

    async def weight_overrules(self, pet_id: int, weight: float,
                               device_id: int | None) -> int | None:
        """The other pet a weighing names instead of `pet_id`, or None.

        A face match is the camera's word and is usually right, but with two
        cats it can name the one looking in rather than the one on the scale:
        a 4.46 kg visit by the 4.6 kg cat was given to the 3.7 kg one. So the
        face yields when the weighing is out of its cat's range AND fits
        exactly one other pet. Out of everyone's range (both cats at once, a
        paw on the edge, a reference that drifted) the face stands: it is
        then the only identity there is, and `plausible` already keeps that
        weighing out of what is learned.
        """
        pet = await self.get(pet_id)
        if pet is None or plausible(reference_weight(pet), weight, weight_tolerance(pet)):
            return None
        match = await self.match_weight(weight, device_id)
        return match if match is not None and match != pet_id else None

    async def _session_weights(self, row: dict) -> list[float]:
        """The weighings other reports of this row's visit already carry."""
        rows = await self._store.session_events(row.get("device_id"), row.get("related_event"))
        weights = []
        for other in rows:
            if other.get("event_uid") == row.get("event_uid"):
                continue
            w = visit_weight(other)
            if w is not None:
                weights.append(w)
        return weights

    async def match_weight(self, weight: float, device_id: int | None) -> int | None:
        """The ONE pet whose reference weight is within tolerance, else None.

        Candidates are the pets assigned to `device_id` plus pets assigned to
        no device at all (unassigned is not the same as "never here"). A pet
        with no reference weight is never a candidate.
        """
        hits = []
        for pet in await self.all():
            ref = reference_weight(pet)
            if ref is None:
                continue
            try:
                devices = json.loads(pet.get("device_ids_json") or "[]")
            except (json.JSONDecodeError, TypeError):
                devices = []
            if devices and device_id not in devices:
                continue
            if abs(weight - ref) <= weight_tolerance(pet):
                hits.append(pet["id"])
        return hits[0] if len(hits) == 1 else None

    async def learn_weight(self, pet_id: int, weight: float | None) -> None:
        """Recompute the pet's reference after a weighed visit was stored:
        the average of her plausible weighings of the last three days
        (`average_weight`).

        Fed from every attribution, our own weight guesses included: a guess
        is within the cat's tolerance by definition, and without them a cat
        the camera rarely recognises would never be learned at all.
        """
        if weight is None or weight <= 0:
            return
        pet = await self.get(pet_id)
        if pet is None:
            return
        ref, tolerance = reference_weight(pet), weight_tolerance(pet)
        if not plausible(ref, weight, tolerance):
            log.info("Ignoring %s g for pet %s: not within %s g of %s g",
                     weight, pet_id, tolerance, ref)
            return
        rows = await self._store.pet_solo_visits(pet_id, limit=300)
        learned = average_weight(_weighings(rows), ref, tolerance)
        if learned is not None:
            await self._store.upsert_pet({"learned_weight": round(learned, 1)}, pet_id=pet_id)

    async def relearn_weights(self, now: float | None = None) -> int:
        """Rebuild every pet's learned weight from its visits. Returns how
        many pets changed.

        Run at startup, so a reference that was carried off before the
        plausibility check existed (one 8 kg weighing averaged in) heals
        itself. What is plausible is judged against the median of the last
        `RELEARN_WINDOW_S` of solo visits -- which odd weighings do not move
        -- or, with fewer than `RELEARN_MIN_VISITS`, against the configured
        weight; the learned weight is then `average_weight` from there.
        """
        now = time.time() if now is None else now
        changed = 0
        for pet in await self.all():
            rows = await self._store.pet_solo_visits(pet["id"], since=now - RELEARN_WINDOW_S)
            readings = _weighings(rows)
            if not readings:
                continue
            grams = [w for _, w in readings]
            configured = to_float(pet.get("weight"), None)
            if len(grams) >= RELEARN_MIN_VISITS or configured is None or configured <= 0:
                anchor: float | None = _median(grams)
            else:
                anchor = configured
            average = average_weight(readings, anchor, weight_tolerance(pet))
            if average is None:
                continue
            learned = round(average, 1)
            if to_float(pet.get("learned_weight"), None) != learned:
                await self._store.upsert_pet({"learned_weight": learned}, pet_id=pet["id"])
                log.info("Pet %s: learned weight %s -> %s g from %d weighings",
                         pet["id"], pet.get("learned_weight"), learned, len(readings))
                changed += 1
        return changed

    def plausible_weight(self, pet: dict) -> Any:
        """`grams -> bool`: whether a weighing can be this pet's, for
        `EventStore.pet_visit_stats`."""
        ref, tolerance = reference_weight(pet), weight_tolerance(pet)
        return lambda grams: plausible(ref, grams, tolerance)

    async def record(self, row: dict, ha_publisher: Any = None) -> int:
        """Attribute, store, learn and republish one ingested event.

        The one path both transports take (`http/handlers/stubs.py`,
        `mqtt/bridge.py`), so the attribution rules cannot drift between them.
        Returns the stored event id.
        """
        is_new = await self._store.get_event_by_uid(row.get("event_uid")) is None
        await self.attribute(row)
        event_id = await self._store.upsert_event(row)

        touched: set[int] = set()
        pet_id = row.get("pet_id")
        if pet_id is not None:
            touched.add(pet_id)
            if row.get("attribution") == ATTR_FACE:
                pet = await self.get(pet_id)

                def rules_out(other: dict) -> bool:
                    w = visit_weight(other)
                    return (pet is not None and w is not None
                            and not plausible(reference_weight(pet), w, weight_tolerance(pet)))

                touched |= await self._store.promote_session_to_face(
                    row.get("device_id"), row.get("related_event"), pet_id, keep=rules_out)
            elif row.get("attribution") == ATTR_WEIGHT:
                # The scale named this cat; a face name the visit already has
                # for another one was the camera seeing the wrong cat.
                touched |= await self._store.clear_session_faces(
                    row.get("device_id"), row.get("related_event"), pet_id)
            co_pet_id = row.get("co_pet_id")
            if co_pet_id is not None:
                touched.add(co_pet_id)
            # Two cats at once weigh as one; that is neither cat's weight.
            elif is_new and row.get("attribution") in (ATTR_FACE, ATTR_MANUAL, ATTR_WEIGHT):
                await self.learn_weight(pet_id, visit_weight(row))
        await self.publish_pets(touched, ha_publisher)
        _schedule_timeline(ha_publisher, row.get("device_id"))
        return event_id

    async def reassign(self, event_id: int, pet_id: int | None,
                       ha_publisher: Any = None,
                       co_pet_id: int | None = None) -> dict | None:
        """The user's correction from the Timeline: this visit was `pet_id`,
        or `pet_id` and `co_pet_id` together.

        Returns the updated row, or None for an unknown event. A one-cat
        correction's weight is learned (a shared visit's is neither cat's), and
        every pet whose stats moved is republished.
        """
        if pet_id is None or co_pet_id == pet_id:
            co_pet_id = None
        result = await self._store.reassign_session(event_id, pet_id, co_pet_id)
        if result is None:
            return None
        row, touched = result
        if co_pet_id is not None:
            touched |= {pet_id, co_pet_id}
        elif pet_id is not None:
            touched.add(pet_id)
            await self.learn_weight(pet_id, visit_weight(row))
        await self.publish_pets(touched, ha_publisher)
        _schedule_timeline(ha_publisher, row.get("device_id"))
        return row

    async def publish_pets(self, pet_ids: set[int], ha_publisher: Any = None) -> None:
        """Republish HA discovery + stats for each pet that still exists."""
        if ha_publisher is None:
            return
        for pid in sorted(pet_ids):
            pet = await self.get(pid)
            if pet:
                await ha_publisher.publish_pet_discovery(pet)
                await ha_publisher.publish_pet_state(pet, self._store)

    async def pet_for_related_event(self, related_event: str) -> dict | None:
        """Best-effort pet lookup for a visit session — used by
        media/pipeline.py to append `· {Pet}` to friendly filenames. Reads
        the most recent event sharing this related_event and its attributed
        pet_id, if any (see events/ingest.py's `pet_id` extraction)."""
        event = await self._store.event_by_related(related_event)
        if not event or event.get("pet_id") is None:
            return None
        return await self.get(event["pet_id"])


def _schedule_timeline(ha_publisher: Any, device_id: int | None) -> None:
    """Ask HA's Timeline sensor for that device to catch up (debounced)."""
    schedule = getattr(ha_publisher, "schedule_timeline", None)
    if callable(schedule):
        schedule(device_id)
