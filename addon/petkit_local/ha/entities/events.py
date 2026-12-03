"""HA `event` entities for litter boxes and feeders — momentary occurrences.

A sensor answers "what is the state now"; these answer "something just
happened" (a pet visit, a cleaning cycle, a feed), which is what automations
actually trigger on. `events/normalize.py::entity_for_event` maps each device
event_type onto one of the entities below and fires it non-retained, so an HA
restart does not replay a visit that happened yesterday.

`options` is the list of event_types HA will accept: an event_type fired but
not listed here is rejected by HA, so the two must be kept in step. The device
event_type strings themselves are not capture-confirmed — see
`events/normalize.py`'s header for what is.

`ha/categories.py` decides which of these lists a given device type gets.
"""
from petkit_local.ha.discovery import EntityDef

LITTER_EVENTS = [
    EntityDef(component="event", key="toilet_event", name="Toilet Event",
              icon="mdi:cat",
              options=["pet_in", "pet_out"]),
    EntityDef(component="event", key="cleaning_event", name="Cleaning Event",
              icon="mdi:broom",
              options=["work_start", "work_continue", "work_suspend",
                       "clean_over", "dump_over", "reset_over"]),
    EntityDef(component="event", key="error_event", name="Error Event",
              icon="mdi:alert",
              options=["error_start", "error_over"]),
]

FEEDER_EVENTS = [
    EntityDef(component="event", key="feeding_event", name="Feeding Event",
              icon="mdi:food",
              options=["feed_start", "feed_stop", "feed_over",
                       "eat_start", "eat_over"]),
]

#: The W7H's events. No other fountain publishes any: the Bluetooth EverSweets
#: run no jobs, report no drinking, and cannot reach us at all.
#:
#: The keys are fixed by `events/normalize.py::KIND_TO_ENTITY`, which dispatches on
#: the event's KIND — so this is `cleaning_event` even though what it fires is a
#: water-treatment job. `options` is not: HA silently rejects an event_type not
#: listed, and the litter list (`work_continue`, `dump_over`, ...) names cycles
#: this device does not have. Before this existed a fountain's `work_start`
#: published to a discovery topic the fountain had never announced.
FOUNTAIN_W7H_EVENTS = [
    EntityDef(component="event", key="cleaning_event", name="Work Event",
              icon="mdi:water-sync",
              options=["work_start", "add_water_over"]),
    EntityDef(component="event", key="drinking_event", name="Drinking Event",
              icon="mdi:cup-water",
              options=["drink_start", "drink_over"]),
    EntityDef(component="event", key="error_event", name="Error Event",
              icon="mdi:alert",
              options=["error_start", "error_over"]),
]

#: The Timeline sensor, on every device that reports events. Its state is when
#: the newest card happened; its `sessions` attribute is the newest cards, as
#: built by `ha/timeline.py`. It reads its own topic (`EntityDef.topic`)
#: because the list is rebuilt from the event store, not from a state report,
#: and is several kilobytes: re-sending it with every telemetry frame would
#: multiply the traffic to HA for nothing.
TIMELINE_ENTITIES = [
    EntityDef(component="sensor", key="timeline", name="Timeline",
              value_path="latest", device_class="timestamp",
              icon="mdi:timeline-clock-outline", topic="timeline",
              attributes_path="attributes"),
]

#: One page of a day's cards, answering petkit-card's `timeline_page` request
#: (`ha/timeline.py::build_page`). Its state is the request id. Listed before
#: the Timeline, which every device keeps as its last entity.
TIMELINE_PAGE_ENTITIES = [
    EntityDef(component="sensor", key="timeline_page", name="Timeline page",
              value_path="req", icon="mdi:timeline-text-outline",
              topic="timeline_page", attributes_path="attributes",
              entity_category="diagnostic"),
]

#: Where petkit-card writes its requests, so that any HA user can make them:
#: `mqtt.publish` is admin-only, `text.set_value` is not (`ha/timeline.py::
#: PAGE_REQUEST`). The value written is the same JSON the card used to publish.
#: Their state topics are for HA's sake only -- the page request shows the last
#: page answered, the pet request's topic is never published and stays unknown.
TIMELINE_REQUEST_ENTITIES = [
    EntityDef(component="text", key="timeline_page_request",
              name="Timeline page request", value_path="req",
              icon="mdi:timeline-text-outline", topic="timeline_page",
              entity_category="diagnostic"),
    EntityDef(component="text", key="timeline_pet_request",
              name="Timeline pet request", value_path="event",
              icon="mdi:paw", topic="timeline_pet",
              entity_category="diagnostic"),
]
