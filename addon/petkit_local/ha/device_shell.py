"""Buttons that run a shell line on the box instead of a `thing/service` command.

**Pack without pressing OK twice.** A T6 holds a remote Dump Litter
(`start_action` 1, which empties the whole drum) and Pack (8) for confirmation
on its own screen: `ctrl`'s `start` service handler (fw 951,
`parse_service_invoke_msg`) tests `action == 1 || action == 8`, shows a
confirmation page and waits. Dump wants one OK press, Pack a double press
(`double_ok_to_pack.aac`). That test is compiled in: no setting
and no server answer changes it (`dev_control_ready` only reads `result`, for a
log line). Every other action runs at once.

The box's own `pktool start_action <n>` reaches `ctrl` another way, msgdispatch
`0x1037` (`dispatch_handler_start_action`), which runs the action exactly as
the immediate path does, with no confirmation page. So Pack goes that way and
Dump Litter keeps its MQTT command, and with it the confirmation that nobody
is in or near the box. Packing only seals the bag; the drum does not turn.

Delivered like the pan buttons (`ha/ptz.py`): one `run_cmd`.
"""
from __future__ import annotations

import logging
from typing import Any

from petkit_local.devices.base import Device
from petkit_local.patchers.common import send_run_cmd

log = logging.getLogger(__name__)

#: Button key -> the shell line. Only models that publish the button get it;
#: `pack_waste` is a Purobot Ultra button (`LITTER_T6_BUTTONS`).
SHELL_BUTTONS: dict[str, str] = {
    "pack_waste": "/app/bin/pktool start_action 8",
}


async def run_shell_button(device: Device, key: str, bridge: Any) -> str:
    """Run button `key`'s shell line on `device`. Returns the transport used."""
    how = await send_run_cmd(device, SHELL_BUTTONS[key], bridge)
    log.info("Button %s for device %d via %s", key, device.petkit_id, how)
    return how
