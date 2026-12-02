"""Panning a Purobot Ultra's camera from Home Assistant, without Agora.

PetKit's app moves the T6 camera from its live view only, over Agora's RTM
channel: `{"cmd":"ptz_ctrl","payload":{"ptz_dir":±1,"type":0|1|2}}`. Nothing of
it crosses MQTT. On the box, `agora` turns that into msgdispatch message
`0x1004` on `ctrl`'s POSIX queue `/msg_dispatch_2`, and `ctrl`
(`dispatch_handler_pk_motor_ptz_ctrl`) moves the motor. Read from firmware 951;
see `web/static/bin/pkptz.c`.

With Local Camera Streaming applied, `agora` is not running, so a small static
helper (`pkptz-mipsel`) sends that same message. A button press is one
`run_cmd`: fetch the helper into `/tmp` if this boot has not yet, then run it.
The message's third word is the RTM user id of the app user driving the
camera (`atoi` of `user_N`); `ctrl` accepts a move only from the current owner
or when nobody owns it, and the helper sends 0, nobody. A live PetKit app
session would own it. `ctrl` keeps every check and limit it applies to the app — it refuses while
the motor is busy, the camera is off, or privacy (home) mode is on, and the
motor stops at its ends (0-2500 steps, 0-180 degrees).

Direction confirmed on a T6 (2026-12-01): `-1` turns the camera left, `+1`
right, as seen in its own stream. The first guess was the other way round;
fixing it meant swapping the signs here, never the keys.
"""
from __future__ import annotations

import logging
from typing import Any

from petkit_local.devices.base import Device, Refused
from petkit_local.patchers.common import send_run_cmd
from petkit_local.utils.coerce import to_int

log = logging.getLogger(__name__)

#: Button key -> (type, dir). type 0 = 70 motor steps (~5 degrees), 1 = 500
#: steps (~36 degrees), 2 = turn the camera around (180 degrees).
PTZ_BUTTONS: dict[str, tuple[int, int]] = {
    "camera_pan_left": (1, -1),
    "camera_pan_right": (1, 1),
    "camera_nudge_left": (0, -1),
    "camera_nudge_right": (0, 1),
    "camera_turn_around": (2, 1),
}

#: In RAM: gone after a reboot, fetched again on the next press. Nothing of
#: ours is written to the device's flash.
DEVICE_PATH = "/tmp/pkptz"


def ptz_shell_command(helper_url: str, ptz_type: int, ptz_dir: int) -> str:
    """The `run_cmd` line for one move.

    Downloaded to a temporary name and renamed only once complete and
    executable, so a failed or partial download is never run.
    """
    p = DEVICE_PATH
    return (f'[ -x {p} ] || {{ wget -q -O {p}.part "{helper_url}" && '
            f'chmod +x {p}.part && mv {p}.part {p}; }}; '
            f'{p} {int(ptz_type)} {int(ptz_dir)}')


async def send_pan(device: Device, key: str, helper_url: str | None, bridge: Any) -> str:
    """Pan for button `key`: one `run_cmd` on the box, delivered like a
    patcher's. Shared by Home Assistant and the panel.

    Returns the transport used. Raises `Refused` when it would do nothing.
    """
    if to_int((device.config.get("local") or {}).get("privacyMode"), 0):
        # ctrl would drop it anyway ("motor is lock by user home"); saying so
        # here is the only way anyone finds out why nothing moved.
        raise Refused("Privacy Mode is on, and the box will not move the camera until it is off")
    if not helper_url:
        raise Refused("api_url is not configured, so the box has nowhere to fetch the pan helper from")
    ptz_type, ptz_dir = PTZ_BUTTONS[key]
    how = await send_run_cmd(device, ptz_shell_command(helper_url, ptz_type, ptz_dir), bridge)
    log.info("Camera %s for device %d (type %d, dir %d) via %s",
             key, device.petkit_id, ptz_type, ptz_dir, how)
    return how
