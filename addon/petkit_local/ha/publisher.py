"""HAPublisher — the add-on's one connection to Home Assistant's MQTT broker.

Everything Home Assistant ever sees about a PetKit device passes through here:
retained discovery configs, retained state and availability, momentary event
entities, per-pet virtual devices, and the reverse direction — HA's writes on
`petkit-local/+/cmd/+`, routed back to the device.

Note the two distinct brokers this codebase talks to. The EMBEDDED broker
(`mqtt/broker.py`) is where the physical device connects with its Aliyun
credentials; the HA broker addressed here is usually Mosquitto in a separate
add-on. They are never the same connection, which is why a device command may
have to travel HA broker -> this class -> `mqtt/bridge.py` -> embedded broker.

The connection is treated as unreliable by design: `start()` reconnects
forever, and because a reconnect costs a full rediscovery of every entity of
every device, a single bad command must not be allowed to cause one (see
`ha/command_router.py`).
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from petkit_local.ai.pets import plausible, reference_weight, weight_tolerance
from petkit_local.devices import defaults
from petkit_local.devices.base import Device
from petkit_local.devices.registry import DeviceRegistry
from petkit_local.ha.categories import (
    get_entities_for_device, get_retired_entities_for_device,
)
from petkit_local.ha.command_router import CommandRouter
from petkit_local.ha.entities.ble import get_ble_entities
from petkit_local.ha.entities.pet import PET_SENSORS
from petkit_local.ha.discovery import EntityDef, build_discovery_payload, discovery_topic
from petkit_local.ha.feed_plan import feed_plan_state
from petkit_local.ha.timeline import PAGE_TOPIC, build_page, build_timeline
from petkit_local.utils.coerce import to_float, to_int
from petkit_local.utils.device_tools import PKPTZ, tool_url
from petkit_local.events.sessions import group_sessions
from petkit_local.devices.state_parsers import apply_consumable_state
from petkit_local.ha.commands import LOCAL_DEFAULTS
from petkit_local.utils.jsonio import read_bytes
from petkit_local.utils.timeutil import local_day_bounds

if TYPE_CHECKING:
    from petkit_local.devices.ble import BLEDevice, BLERegistry
    from petkit_local.events.store import EventStore
    from petkit_local.mqtt.bridge import MQTTBridge
    from petkit_local.web.hub import EventHub

log = logging.getLogger(__name__)

#: Where a device's Timeline sensor reads (`ha/entities/events.py`).
TIMELINE_TOPIC = "timeline"
#: Event rows read per rebuild: the newest 20 cards with room to spare.
TIMELINE_ROWS = 400
#: How long a burst of reports and media gets to settle before the rebuild.
TIMELINE_DEBOUNCE_S = 3.0


def device_is_stale(device: Device, now: float, timeout: int) -> bool:
    """True if the device hasn't been heard from within `timeout` seconds.

    A freshly-created device that has never reported (last_seen == 0) is not
    considered stale until it has been seen at least once.

    `last_mqtt` counts as contact, and has to: a device that gets onto the
    broker stops polling the HTTP heartbeat altogether, so judging it on HTTP
    alone marks the healthiest devices offline and — worse — clears
    `mqtt_connected` below, sending their commands to a queue that is never
    drained again.
    """
    last_seen = max(device.last_heartbeat, device.last_state_report,
                    device.last_seen, device.last_mqtt)
    if last_seen <= 0:
        return False
    return (now - last_seen) > timeout


class HAPublisher:
    """Publishes devices to Home Assistant over MQTT and applies HA's commands.

    One instance per process, owning one aiomqtt connection to the HA broker.
    Every `publish_*` method is a no-op while that connection is down — losing
    a state update is harmless (the next report re-publishes it, and everything
    that matters is published retained), whereas raising would propagate into
    HTTP handlers and the MQTT bridge that call these from their own paths.

    The other direction — what HA writes back — is `ha/command_router.py`,
    which this class owns, subscribes for and hands its messages to.
    """

    def __init__(self, registry: DeviceRegistry, config: dict[str, Any],
                 ble_registry: BLERegistry | None = None,
                 hub: EventHub | None = None) -> None:
        """Capture the HA broker settings; nothing connects until `start()`.

        Args:
            config: The add-on options dict. Read here: `ha_mqtt_host` (empty
                disables HA publishing entirely), `ha_mqtt_port`,
                `ha_mqtt_user`, `ha_mqtt_pass`, `ha_discovery_prefix` and
                `media_root`. Every key is optional and defaulted, so a bare
                `{}` yields a publisher that starts and immediately opts out.
            ble_registry: Omit when the install has no BLE accessories — the
                BLE `publish_*` methods then simply do nothing.
            hub: Web-panel event hub, notified when the watchdog takes a device
                offline. Optional so the publisher works headless.
        """
        self._registry = registry
        self._ble_registry = ble_registry
        self._hub = hub
        #: The camera sidecar, assigned by `main.py` once both exist. Public and
        #: optional rather than a constructor argument, because the publisher is
        #: built before it and works fine headless — with no sidecar the Camera
        #: Stream URL sensor simply stays empty.
        self.go2rtc: Any | None = None
        #: The pets and the store their stats come from, assigned by `main.py`
        #: like `go2rtc`. With both set, every (re)connect republishes each pet,
        #: so its sensors read "0 visits today" from the start instead of
        #: `unknown` until that pet's next visit.
        self.pet_registry: Any | None = None
        self.event_store: EventStore | None = None
        self._host = config.get("ha_mqtt_host", "localhost")
        self._port = config.get("ha_mqtt_port", 1883)
        self._user = config.get("ha_mqtt_user", "")
        self._password = config.get("ha_mqtt_pass", "")
        self._prefix = config.get("ha_discovery_prefix", "homeassistant")
        self._media_root = config.get("media_root", "/media/petkit")
        #: The device API's own address, for the helpers a device fetches from
        #: it (`utils/device_tools.py`).
        self._api_url = config.get("api_url", "")
        self._client = None
        self._connected = False
        self._commands = CommandRouter(self, registry, ble_registry)
        #: The options each live-option select was last announced with, by
        #: device then key — what `publish_state` compares against.
        self._live_options: dict[int, dict[str, list]] = {}
        #: Pending debounced Timeline rebuilds, by device id.
        self._timeline_tasks: dict[int, asyncio.Task] = {}

    @property
    def ptz_helper_url(self) -> str | None:
        """Where a Purobot Ultra fetches the camera-pan helper (`ha/ptz.py`)."""
        return tool_url(self._api_url, PKPTZ)

    @property
    def connected(self) -> bool:
        """Whether entities are actually reaching Home Assistant right now.

        Public because the panel reports it, and it has to be THIS client that
        it reports: the DEVICE-facing bridge's client is up whenever the
        embedded broker is, so an indicator reading that one and labelled
        "Bridge -> HA" answers a different question and stays green with HA
        publishing switched off entirely.
        """
        return bool(self._client and self._connected)

    def set_command_sink(self, sink: MQTTBridge) -> None:
        """Wire the MQTT bridge so HA setting changes reach the device in real time."""
        self._commands.set_command_sink(sink)

    async def start(self) -> None:
        """Connect to the HA broker and serve commands, reconnecting forever.

        Returns (instead of looping) only when publishing is disabled outright:
        no `ha_mqtt_host` configured, or aiomqtt missing.
        """
        if not self._host:
            # WARNING, not INFO. Getting this far means HA publishing was wanted
            # — `--no-ha` never constructs a publisher at all — so an empty host
            # is a misconfiguration, and its symptom is the confusing one: the
            # device works, the panel works, and Home Assistant shows nothing.
            # It is the one thing an install with a non-Mosquitto broker has to
            # set, and at INFO it was lost in the startup noise.
            log.warning("No HA MQTT broker configured, so NOTHING will appear in Home "
                        "Assistant. Set the ha_mqtt_host option (plus ha_mqtt_user / "
                        "ha_mqtt_pass if your broker needs them). The Mosquitto add-on "
                        "is detected automatically; any other broker has to be named.")
            return
        try:
            import aiomqtt  # noqa: PLC0415 - optional dependency, probed at use
        except ImportError:
            log.warning("aiomqtt not installed - HA MQTT publishing disabled")
            return

        fails = 0
        while True:
            try:
                async with aiomqtt.Client(
                    hostname=self._host,
                    port=self._port,
                    username=self._user or None,
                    password=self._password or None,
                    identifier="petkit-local",
                ) as client:
                    self._client = client
                    self._connected = True
                    fails = 0
                    log.info("Connected to HA MQTT broker at %s:%d", self._host, self._port)

                    await self._publish_all_discovery()

                    await client.subscribe("petkit-local/+/cmd/+")
                    log.info("Subscribed to petkit-local/+/cmd/+")

                    # aiomqtt signals a lost connection by raising MqttError out
                    # of the message iterator — that one must reach the handler
                    # below, unlike a per-command failure.
                    await self._commands.consume_commands(client.messages,
                                                          (aiomqtt.MqttError,))

            except Exception as e:
                self._connected = False
                fails += 1
                delay = min(60, 5 * fails)
                # Log the first couple failures, then only occasionally — no spam.
                if fails <= 2 or fails % 6 == 0:
                    log.warning("HA MQTT (%s:%d) not reachable (%s); retrying every %ds. "
                                "Check the ha_mqtt_host/user/pass options.",
                                self._host, self._port, e, delay)
                await asyncio.sleep(delay)

    async def _publish_all_discovery(self) -> None:
        """Re-announce every known device and BLE accessory after a connect.

        HA discards its MQTT entity registry when the broker link drops, so a
        reconnect has to replay all of it — this is why one malformed command
        must never be allowed to force a reconnect.
        """
        for device in self._registry.all():
            await self.publish_discovery(device)
            await self.publish_availability(device)
            await self.publish_timeline(device)
        if self._ble_registry:
            for ble_dev in self._ble_registry.all():
                await self.publish_ble_discovery(ble_dev)
                await self.publish_ble_state(ble_dev)
        await self.publish_all_pets()

    async def publish_all_pets(self) -> None:
        """Announce every pet and its current stats (see `pet_registry`).

        Never raises: this runs inside the connect loop, where an exception
        would read as a lost broker and force a reconnect — which would run
        this again, forever. A pet that fails is skipped, the rest go out.
        """
        if self.pet_registry is None or self.event_store is None:
            return
        try:
            pets = await self.pet_registry.all()
        except Exception:
            log.warning("Could not list pets to publish", exc_info=True)
            return
        for pet in pets:
            try:
                await self.publish_pet_discovery(pet)
                await self.publish_pet_state(pet, self.event_store)
            except Exception:
                log.warning("Could not publish pet %s", pet.get("id"), exc_info=True)

    async def pet_day_rollover(self, max_sleep: float = 900.0,
                               clock: Callable[[], float] = time.time,
                               sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep) -> None:
        """Republish every pet and Timeline when the LOCAL day changes. Runs forever.

        A pet's stats are only recomputed when one of its events lands, so
        without this Visits Today kept yesterday's count until the first visit
        after midnight. The wait is capped at `max_sleep` and the day compared
        by label rather than trusted to one long sleep: a host that suspends,
        a clock that jumps or a DST change must not make it miss a midnight.

        `clock`/`sleep` are injectable for tests.
        """
        day = local_day_bounds(now=clock())[2]
        while True:
            _, end, _ = local_day_bounds(now=clock())
            # One second past midnight, so the stats are computed in the new day.
            await sleep(min(max_sleep, max(1.0, end - clock() + 1.0)))
            today = local_day_bounds(now=clock())[2]
            if today != day:
                day = today
                await self.publish_all_pets()
                # Today's counts on every Timeline start again at zero.
                for device in self._registry.all():
                    await self.publish_timeline(device)

    async def availability_watchdog(self, timeout: int, interval: float | None = None) -> None:
        """Periodically flip stale devices to offline in HA. Runs forever.

        Without this, `device.online` is only ever set True (on contact) and a
        disconnected device would show as available forever with stale sensors.

        Args:
            timeout: Seconds without contact after which a device is stale.
            interval: Poll period; defaults to half the timeout, clamped to
                15-30s so a long offline_timeout doesn't make the watchdog
                itself the source of the reporting lag.
        """
        if interval is None:
            interval = max(15.0, min(30.0, timeout / 2))
        while True:
            await asyncio.sleep(interval)
            now = time.time()
            for device in self._registry.all():
                if device.online and device_is_stale(device, now, timeout):
                    device.online = False
                    device.mqtt_connected = False
                    log.info("Device %d (%s) marked offline (no contact for >%ds)",
                             device.petkit_id, device.device_type, timeout)
                    await self.publish_availability(device)
                    if self._hub:
                        self._hub.publish("connect", device.petkit_id,
                                          f"offline (no contact for >{timeout}s)")

    async def publish_discovery(self, device: Device) -> None:
        """Announce every entity of `device` and rebuild its command index."""
        if not self._client or not self._connected:
            return

        entities = _with_live_options(get_entities_for_device(device),
                                      self._build_state(device))

        # Rebuild the command-routing index for this device.
        self._commands.set_entities(device.petkit_id, entities)
        self._live_options[device.petkit_id] = _live_options_of(entities)

        for entity in entities:
            await self._emit_discovery(device, entity)

        # An empty retained config is how HA is told an entity is gone.
        for entity in get_retired_entities_for_device(device):
            await self._emit(discovery_topic(entity, device.petkit_id, self._prefix), "",
                             retain=True)

        log.info("Published %d discovery configs for %s (id=%d)", len(entities), device.device_type, device.petkit_id)

    async def _emit_discovery(self, device: Device, entity: EntityDef) -> None:
        """Announce one entity of `device` (a retained config message)."""
        payload = build_discovery_payload(
            entity=entity,
            device_id=device.petkit_id,
            device_type=device.device_type,
            device_name=f"PetKit {device.device_type.upper()} {device.serial_number}",
            serial_number=device.serial_number,
            state_topic=f"petkit-local/{device.petkit_id}/state",
        )
        await self._emit(discovery_topic(entity, device.petkit_id, self._prefix),
                         json.dumps(payload), retain=True)

    async def unpublish_discovery(self, device: Device) -> None:
        """Remove every HA entity of `device` by publishing empty payloads."""
        if not self._client or not self._connected:
            return

        entities = get_entities_for_device(device)
        self._commands.clear_entities(device.petkit_id)

        for entity in entities:
            topic = discovery_topic(entity, device.petkit_id, self._prefix)
            await self._emit(topic, "", retain=True)

        for suffix in ("state", "availability", TIMELINE_TOPIC):
            await self._emit(f"petkit-local/{device.petkit_id}/{suffix}", "", retain=True)

        log.info("Unpublished %d discovery configs for %s (id=%d)",
                 len(entities), device.device_type, device.petkit_id)

    async def _emit(self, topic: str, payload: Any, *, retain: bool = True) -> bool:
        """Publish one message, never raising. Returns whether it went out.

        Every `publish_*` guards with `if not self._client or not self._connected`
        and then awaited the publish directly, which is a check-then-act: the
        broker can drop between the two. `_connected` is only cleared after
        aiomqtt raises out of the message iterator and `start()`'s `async with`
        unwinds, so there is a real window where the client looks live and the
        publish raises `MqttError`. Restart the Mosquitto add-on and a
        `dev_event_report` arriving in that window reached `publish_state` and
        turned into an HTTP 500 at the DEVICE, which then retried forever —
        exactly what this class's docstring promises cannot happen.

        A failure also drops `_connected` here, so the rest of a fan-out (a
        discovery pass is one publish per entity) stops immediately instead of
        raising once per entity; `start()`'s retry loop owns reconnection.
        """
        client = self._client
        if not client or not self._connected:
            return False
        try:
            await client.publish(topic, payload, retain=retain)
            return True
        except Exception as e:
            self._connected = False
            log.warning("HA MQTT publish to %s failed (%s); pausing until reconnect", topic, e)
            return False

    async def publish_state(self, device: Device) -> None:
        """Publish the device's full state document (retained, one topic)."""
        if not self._client or not self._connected:
            return

        state_topic = f"petkit-local/{device.petkit_id}/state"
        state_data = self._build_state(device)
        await self._refresh_live_options(device, state_data)
        await self._emit(state_topic, json.dumps(state_data), retain=True)

    async def _refresh_live_options(self, device: Device, state_data: dict) -> None:
        """Re-announce a select whose options moved on since it was announced.

        Before the state, not after: HA drops a select state that is not one of
        the options it holds, so the new list has to be there first. Only
        devices that were announced at all are touched — one with no entry
        has not been through `publish_discovery` yet, which will do it.
        """
        announced = self._live_options.get(device.petkit_id)
        if not announced:
            return
        entities = _with_live_options(get_entities_for_device(device), state_data)
        current = _live_options_of(entities)
        if current == announced:
            return
        self._commands.set_entities(device.petkit_id, entities)
        self._live_options[device.petkit_id] = current
        for entity in entities:
            if entity.options_path and current.get(entity.key) != announced.get(entity.key):
                await self._emit_discovery(device, entity)

    async def publish_availability(self, device: Device) -> None:
        """Publish `online`/`offline` for every entity of the device."""
        if not self._client or not self._connected:
            return

        topic = f"petkit-local/{device.petkit_id}/availability"
        payload = "online" if device.online else "offline"
        await self._emit(topic, payload, retain=True)

    async def publish_event(self, device: Device, entity_suffix: str, event_type: str,
                            attrs: dict | None = None) -> None:
        """Fire an HA `event` entity (momentary, so explicitly NOT retained).

        A retained event would re-fire on every HA restart, which for a toilet
        visit or an error would look like the thing just happened again.
        """
        if not self._client or not self._connected:
            return
        topic = f"petkit-local/{device.petkit_id}/event/{entity_suffix}"
        doc = {"event_type": event_type}
        if attrs:
            doc.update(attrs)
        await self._emit(topic, json.dumps(doc), retain=False)

    async def publish_media_ready(self, device: Device, media: dict | None) -> None:
        """Push a freshly-processed file (media/pipeline.py) to HA: the raw
        JPEG bytes for a snapshot (`image` entity, self-contained — no
        reachable-URL scheme needed), and/or the media path (relative to the
        HA media root) for a clip (`sensor` state).

        Args:
            media: An EventStore media row, or None. Anything that isn't a
                `ready` row with a `media_path` is ignored, so callers can pass
                a pipeline result straight through without pre-checking it.
        """
        if not self._client or not self._connected or not media:
            return
        if media.get("status") != "ready" or not media.get("media_path"):
            return

        path = media["media_path"]
        category = media.get("category")
        # A card's snapshot/clip links appear once the file is ready.
        self.schedule_timeline(device.petkit_id)

        # Categories are media *roles* (see events/ingest.py). Snapshot roles
        # are the still images: the per-event poster and the waste gallery.
        if category in ("eventImage", "wasteCheck"):
            # Snapshots run to a few MB and arrive in bursts (the waste gallery
            # is ~5 photos per cleaning), so the read goes off the event loop.
            try:
                data = await asyncio.to_thread(read_bytes, path)
            except OSError as e:
                log.warning("Could not read media file for HA snapshot push (%s): %s", path, e)
            else:
                topic = f"petkit-local/{device.petkit_id}/last_snapshot"
                await self._emit(topic, data, retain=True)

        # ...and the clip roles are the playable videos. `cloudDouble` is
        # excluded on purpose: it's a low-res duplicate of fullVideo, so it
        # would keep overwriting Last Clip with the worse copy.
        if category in ("fullVideo", "dynamicVideo", "highLight"):
            device.state["lastClipPath"] = self._relative_media_path(path)
            await self.publish_state(device)

    # --- the Timeline sensor -------------------------------------------------

    async def publish_timeline(self, device: Device) -> None:
        """Rebuild and publish one device's Timeline sensor (`ha/timeline.py`).

        Never raises: it runs inside the connect loop and after an ingest, and
        neither may fail because the event store had a bad moment.
        """
        if not self._client or not self._connected or self.event_store is None:
            return
        try:
            rows = await self.event_store.query_timeline(device_id=device.petkit_id,
                                                         limit=TIMELINE_ROWS)
            sessions = group_sessions(rows)
            # The oldest card may have lost reports to the row limit, so it is
            # dropped rather than shown half-built.
            if len(rows) >= TIMELINE_ROWS and sessions:
                sessions.pop()
            # Today's numbers come from the whole local day, which a busy day
            # can stretch past the newest cards.
            start, end, _ = local_day_bounds()
            today = group_sessions(await self.event_store.query_timeline(
                device_id=device.petkit_id, start_ts=start, end_ts=end, limit=2000))
            pets: dict[int, dict] = {}
            if self.pet_registry is not None:
                pets = {p["id"]: p for p in await self.pet_registry.all()}
            doc = build_timeline(sessions, pets, device.device_type, self._media_root,
                                 today=today)
            # What a card needs to correct a visit: who it can pick from (the
            # pets on this device, and those on none, as `match_weight` has
            # it) and which device to send the correction for. A few dozen
            # bytes, well inside the room MAX_ATTR_BYTES leaves under 16 KiB.
            doc["attributes"]["pets"] = [
                [p["id"], p["name"]] for p in pets.values()
                if _pet_on_device(p, device.petkit_id)]
            doc["attributes"]["device"] = device.petkit_id
        except Exception:
            log.warning("Could not build the Timeline for %s", device.petkit_id, exc_info=True)
            return
        await self._emit(f"petkit-local/{device.petkit_id}/{TIMELINE_TOPIC}",
                         json.dumps(doc), retain=True)

    async def apply_stream_command(self, device_id: int, payload: str) -> bool:
        """petkit-card asking for a camera's stream ahead of time:
        `{"warm": seconds, "exclusive": bool}` holds it open
        (`media/go2rtc.py::warm`), and `exclusive` lets go of every other
        camera held -- the one being opened is the one that matters.
        `{"cool": true}` lets go of this one. Returns whether a stream is held.
        """
        device = self._registry.get(device_id)
        if device is None or self.go2rtc is None:
            return False
        try:
            body = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            body = None
        if not isinstance(body, dict):
            log.warning("Ignoring malformed stream request for %s: %.120s", device_id, payload)
            return False
        if body.get("exclusive"):
            self.go2rtc.cool(keep=device)
        if body.get("cool"):
            self.go2rtc.cool(device)
            return False
        seconds = to_float(body.get("warm"), None)
        if seconds is None or seconds <= 0:
            return False
        return self.go2rtc.warm(device, seconds)

    async def publish_timeline_page(self, device_id: int, payload: str) -> bool:
        """petkit-card's "load more": `{"req", "date", "before", "filter"}`.

        Answers with one page of that local day's cards on the `timeline_page`
        sensor (`ha/timeline.py::build_page`). `date` is `YYYY-MM-DD` (absent:
        today), `before` an epoch to continue below, `filter` a chip. The topic
        is open to anything on HA's broker, so everything is coerced and a
        malformed request is dropped with a log line. Returns whether a page
        was published.
        """
        device = self._registry.get(device_id)
        if (device is None or not self._client or not self._connected
                or self.event_store is None):
            return False
        try:
            body = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            body = None
        if not isinstance(body, dict):
            log.warning("Ignoring malformed timeline page request for %s: %.120s",
                        device_id, payload)
            return False
        req = str(body.get("req") or "")[:64]
        filt = str(body.get("filter") or "all")[:32]
        before = to_float(body.get("before"), None)
        date = body.get("date") if isinstance(body.get("date"), str) else None
        try:
            start, end, day = local_day_bounds(date)
            day_sessions = group_sessions(await self.event_store.query_timeline(
                device_id=device_id, start_ts=start, end_ts=end, limit=4000))
            pets: dict[int, dict] = {}
            if self.pet_registry is not None:
                pets = {p["id"]: p for p in await self.pet_registry.all()}
            doc = build_page(day_sessions, pets, device.device_type, self._media_root,
                             req=req, date=day, before=before, filt=filt)
        except Exception:
            log.warning("Could not build a Timeline page for %s", device_id, exc_info=True)
            return False
        # Not retained: a page answers one request and is stale a moment later.
        await self._emit(f"petkit-local/{device_id}/{PAGE_TOPIC}", json.dumps(doc),
                         retain=False)
        return True

    async def apply_pet_command(self, device_id: int, payload: str) -> bool:
        """petkit-card's "who was this?": `{"event": id, "pets": [...]}`.

        `pets` is `[]` (nobody), `[a]`, or `[a, b]` for a visit two cats made
        together. Applied exactly like the panel's picker
        (`PetRegistry.reassign`), which republishes the pets and this device's
        Timeline. Anything malformed, a pet that does not exist, or an event
        of another device is refused with a log line: the topic is open to
        anything on HA's broker. Returns whether it was applied.
        """
        try:
            body = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("pets"), list):
            log.warning("Ignoring malformed pet correction for %s: %.120s", device_id, payload)
            return False
        event_id = to_int(body.get("event"), None)
        pet_ids = [to_int(p, None) for p in body["pets"]]
        if (event_id is None or len(pet_ids) > 2 or None in pet_ids
                or len(set(pet_ids)) != len(pet_ids) or self.pet_registry is None
                or self.event_store is None):
            log.warning("Ignoring pet correction for %s: %.120s", device_id, payload)
            return False
        for pid in pet_ids:
            if await self.pet_registry.get(pid) is None:
                log.warning("Pet correction names unknown pet %s", pid)
                return False
        event = await self.event_store.get_event(event_id)
        if event is None or event.get("device_id") != device_id:
            log.warning("Pet correction for event %s, which is not device %s's",
                        event_id, device_id)
            return False
        await self.pet_registry.reassign(
            event_id, pet_ids[0] if pet_ids else None, self,
            co_pet_id=pet_ids[1] if len(pet_ids) == 2 else None)
        log.info("Visit %s on %s set to pets %s from Home Assistant",
                 event_id, device_id, pet_ids)
        return True

    def schedule_timeline(self, device_id: int | None,
                          delay: float = TIMELINE_DEBOUNCE_S) -> None:
        """Republish a device's Timeline shortly, once per burst.

        One visit arrives as several reports and its media trickles in after
        it, so rebuilding on each would query the store a dozen times for one
        card. A call while one is pending does nothing: the pending rebuild
        reads the store when it runs, so it sees this change too.
        """
        if device_id is None:
            return
        pending = self._timeline_tasks.get(device_id)
        if pending is not None and not pending.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _later() -> None:
            await asyncio.sleep(delay)
            device = self._registry.get(device_id)
            if device is not None:
                await self.publish_timeline(device)

        self._timeline_tasks[device_id] = loop.create_task(_later())

    # --- per-pet virtual devices -------------------------------------------

    def _pet_identifiers(self, pet_id: int) -> list[str]:
        """HA device identity for a pet — a namespace of its own.

        Pet ids and device ids are independent counters, so `petkit_1` could
        mean either; the `petkit_pet_` prefix keeps them from colliding.
        """
        return [f"petkit_pet_{pet_id}"]

    async def publish_pet_discovery(self, pet: dict) -> None:
        """Announce a pet as its own virtual HA device (see ai/pets.py)."""
        if not self._client or not self._connected:
            return
        identifiers = self._pet_identifiers(pet["id"])
        state_topic = f"petkit-local/pet/{pet['id']}/state"
        avail_topic = f"petkit-local/pet/{pet['id']}/availability"

        for entity in PET_SENSORS:
            topic = discovery_topic(entity, pet["id"], self._prefix, identifiers=identifiers)
            payload = build_discovery_payload(
                entity=entity, device_id=pet["id"], device_type="pet",
                device_name=pet["name"], serial_number=f"pet-{pet['id']}",
                state_topic=state_topic, identifiers=identifiers,
                availability_topic=avail_topic,
            )
            await self._emit(topic, json.dumps(payload), retain=True)

        await self._emit(avail_topic, "online", retain=True)
        log.info("Published %d discovery configs for pet %r (id=%d)",
                 len(PET_SENSORS), pet["name"], pet["id"])

    async def publish_pet_state(self, pet: dict, store: EventStore) -> None:
        """Publish a pet's visit statistics, derived from the event store.

        Unlike a device, a pet has no state of its own — every value here is
        recomputed from recorded events, so this has to be called whenever a
        pet-attributed event lands.
        """
        if not self._client or not self._connected:
            return
        ref, tolerance = reference_weight(pet), weight_tolerance(pet)
        stats = await store.pet_visit_stats(
            pet["id"], plausible=lambda g: plausible(ref, g, tolerance))

        last_device_used = ""
        if stats.get("last_device_id") is not None:
            dev = self._registry.get(stats["last_device_id"])
            if dev:
                last_device_used = f"{dev.device_type.upper()} {dev.serial_number}".strip()

        last_visit_iso = None
        if stats.get("last_visit_ts"):
            last_visit_iso = datetime.fromtimestamp(stats["last_visit_ts"], tz=timezone.utc).isoformat()

        state = {
            "state": {
                "lastVisit": last_visit_iso,
                "visitsToday": stats.get("visits_today", 0),
                "lastVisitWeight": stats.get("last_visit_weight"),
                # The learned reference: the average of the last three days'
                # plausible weighings (`ai/pets.py::average_weight`). This is
                # the one to chart; Last Visit Weight is one reading.
                "weight": round(ref) if ref is not None else None,
                "lastVisitDuration": stats.get("last_visit_duration"),
                "lastDeviceUsed": last_device_used,
                # How the last visit was attributed, exposed as attributes on
                # Last Visit: face / weight / manual.
                "lastVisitAttributes": {"attribution": stats.get("last_visit_attribution")},
            }
        }
        topic = f"petkit-local/pet/{pet['id']}/state"
        await self._emit(topic, json.dumps(state), retain=True)

    def _relative_media_path(self, path: str) -> str:
        """Path as HA's media browser addresses it: relative to the media root.

        Falls back to the absolute path when the two live on different drives
        (`relpath` raises ValueError on Windows in that case) — a wrong-looking
        sensor value beats an exception on the media pipeline's path.
        """
        try:
            return os.path.relpath(path, self._media_root)
        except ValueError:
            return path

    # --- BLE accessories (K3 Pura Air spray, W5 fountain) -----------------

    async def publish_ble_discovery(self, ble_dev: BLEDevice) -> None:
        """Announce a BLE accessory as its own HA device.

        A BLE accessory has no MQTT session of its own — its data is relayed by
        the WiFi device it is linked to — but it gets a separate HA device so
        its battery/consumables don't masquerade as the parent's.
        """
        if not self._client or not self._connected:
            return
        entities = get_ble_entities(ble_dev.ble_type)
        # Same routing table a real device gets. Without it every command
        # published to an accessory's topic was dropped as "unknown entity",
        # which is how the accessories stayed read-only long after they had
        # switches.
        self._commands.set_entities(ble_dev.petkit_id, entities)
        state_topic = f"petkit-local/{ble_dev.petkit_id}/state"
        device_name = f"PetKit {ble_dev.ble_type.upper()} {ble_dev.serial_number}".strip()
        for entity in entities:
            topic = discovery_topic(entity, ble_dev.petkit_id, self._prefix)
            payload = build_discovery_payload(
                entity=entity,
                device_id=ble_dev.petkit_id,
                device_type=ble_dev.ble_type,
                device_name=device_name,
                serial_number=ble_dev.serial_number,
                state_topic=state_topic,
            )
            await self._emit(topic, json.dumps(payload), retain=True)
        if entities:
            await self._emit(f"petkit-local/{ble_dev.petkit_id}/availability", "online", retain=True)
            log.info("Published %d discovery configs for BLE %s (id=%d)",
                     len(entities), ble_dev.ble_type, ble_dev.petkit_id)

    async def publish_ble_state(self, ble_dev: BLEDevice) -> None:
        """Publish a BLE accessory's state document (retained)."""
        if not self._client or not self._connected:
            return
        topic = f"petkit-local/{ble_dev.petkit_id}/state"
        await self._emit(topic, json.dumps(ble_dev.state or {}), retain=True)

    def _build_state(self, device: Device) -> dict[str, Any]:
        """Assemble the one state document every entity template reads.

        Returns:
            ``{"state": {...device telemetry...}, "settings": {...},
            "schedule": "<json string>", "feed_schedule": "<json string>",
            "capabilities": {name: bool}, "local": {...}}``. The two schedules
            are JSON *strings* on purpose: they back `text` entities, whose
            value is a string. The top-level keys are exactly the first segment
            of every EntityDef.value_path.

    `local` holds the controls that never leave this add-on -- today the
    per-hopper portion counts a dual-hopper feed reads
    (`ha/commands.py::LOCAL_VALUE_PREFIX`). It is published like anything else
    because an HA `number` has to read its own value back; what makes it
    different is only that nothing writes it to the device.

    A consumable countdown is recomputed HERE rather than only when a report
    arrives, for two reasons: it decrements with the calendar, so a device that
    goes quiet for three days would otherwise serve a three-day-stale number,
    and the N50's countdown has no device input at all -- it would read unknown
    until the next contact even though the date is sitting in config.
        """
        apply_consumable_state(device)
        state = device.state or {}
        # Derived here for the same reason the consumable countdown is: it
        # depends on things no state report carries — the device's IP, whether it
        # is actually serving a stream, and whether the sidecar is up — so
        # computing it only when a report arrives would leave it stale after any
        # of them changed.
        #
        # This is the RTSP URL and never the device's own FLV one. Home Assistant
        # opens whatever it is given with PyAV, and the FLV segfaults libav and
        # restarts the whole of HA (see `media/go2rtc.py`). Handing that address
        # to an HA entity would be handing over the crash.
        rtsp = self.go2rtc.stream_url_for(device) if self.go2rtc else ""
        if rtsp:
            state["streamUrl"] = rtsp
        else:
            state.pop("streamUrl", None)
        # Defaults MERGED UNDER what is stored, not substituted for it. A
        # settings write records only the field it changed, so substituting
        # made the first change to any setting the moment every OTHER
        # switch/number/select on that device went "unknown" — the stored dict
        # had exactly one key and the defaults were no longer consulted.
        settings = {**defaults.default_settings(device),
                    **(device.config.get("settings") or {})}
        # `schedule`/`feed_schedule` back the raw-JSON text entities.
        enabled = device.enabled_capabilities()
        return {
            "state": state,
            "settings": settings,
            "schedule": json.dumps(device.config.get("schedule", [])),
            "feed_schedule": json.dumps(device.config.get("feed_schedule", {})),
            "capabilities": {ct: (ct in enabled) for ct in Device.CAPABILITY_TYPES},
            "local": {**LOCAL_DEFAULTS, **(device.config.get("local") or {})},
            # The coming week of feeds, for the plan controls (ha/feed_plan.py).
            # Only for a feeder: on anything else it would be an empty plan
            # computed on every state report for nothing.
            **({"feed_plan": feed_plan_state(device)} if device.is_feeder else {}),
        }


def _dig(doc: Any, path: str) -> Any:
    """The value at dot `path` in `doc`, or None anywhere along the way."""
    for part in path.split("."):
        if not isinstance(doc, dict):
            return None
        doc = doc.get(part)
    return doc


def _with_live_options(entities: list[EntityDef], state_data: dict) -> list[EntityDef]:
    """`entities`, with each `options_path` select's options filled in from
    `state_data`. A malformed block leaves the entity's static options."""
    out = []
    for entity in entities:
        if entity.options_path:
            live = _dig(state_data, entity.options_path) or {}
            options = live.get("options") if isinstance(live, dict) else None
            values = live.get("values") if isinstance(live, dict) else None
            if (isinstance(options, list) and isinstance(values, list)
                    and options and len(options) == len(values)):
                entity = dataclasses.replace(entity, options=list(options),
                                             option_values=list(values))
        out.append(entity)
    return out


def _live_options_of(entities: list[EntityDef]) -> dict[str, list]:
    return {e.key: [e.options, e.option_values] for e in entities if e.options_path}


def _pet_on_device(pet: dict, device_id: int) -> bool:
    """A pet linked to `device_id`, or to no device at all (unassigned is not
    the same as "never here")."""
    try:
        devices = json.loads(pet.get("device_ids_json") or "[]")
    except (json.JSONDecodeError, TypeError):
        devices = []
    return not devices or device_id in devices
