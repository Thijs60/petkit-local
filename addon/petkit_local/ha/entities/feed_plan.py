"""A feeder's coming week: skip a meal, add a one-off — one day, schedule untouched.

Mixed components in one list, like `camera.py`, because they are one control
and mean nothing apart: the select names the feed the Skip/Restore buttons act
on, and the time is what Add One-off Feed reads. What each does is in
`ha/feed_plan.py`; the portions are the Hopper 1/2 Portions the Feed button
already uses (`numbers.py::FEEDER_DUAL_NUMBERS`).

D4SH only. Its plan — `latest[]` and the `property.set{feed}` push — is the one
confirmed from captures (`http/handlers/feed.py`); no other feeder's has been
seen.
"""
from petkit_local.ha.discovery import EntityDef

FEEDER_PLAN_ENTITIES = [
    EntityDef(component="sensor", key="next_feed", name="Next Feed",
              value_path="feed_plan.next", device_class="timestamp",
              icon="mdi:food-clock", attributes_path="feed_plan.upcoming"),
    # Static options are a placeholder: the real ones are the coming week's
    # feeds, filled in per announcement from `options_path`.
    EntityDef(component="select", key="upcoming_feed", name="Upcoming Feed",
              value_path="feed_plan.choice", icon="mdi:calendar-clock",
              options=["No feeds coming up"], option_values=[""],
              options_path="feed_plan.choices"),
    EntityDef(component="button", key="skip_feed", name="Skip Feed",
              icon="mdi:debug-step-over"),
    EntityDef(component="button", key="restore_feed", name="Restore Feed",
              icon="mdi:restore"),
    EntityDef(component="time", key="one_off_feed_time", name="One-off Feed Time",
              value_path="local.oneOffTime", icon="mdi:clock-plus-outline"),
    EntityDef(component="button", key="add_one_off_feed", name="Add One-off Feed",
              icon="mdi:food-variant"),
]
