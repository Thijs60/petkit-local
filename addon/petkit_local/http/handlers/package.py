"""dev_package_auth — approve a Purobot Ultra's waste-bag cartridge.

A T6 reads a new cartridge's NFC tag and asks, every 15-60 s until it gets an
answer it accepts, `GET dev_package_auth?sn=<cartridge serial>&secret=<tag
secret>`. Until then it refuses every cleaning with `package_U` and reports
`packageInstall: 0`. The catch-all's `{"result": {}}` is NOT accepted: a T6
asked for 12 minutes on 2026-12-17 and never activated the cartridge.

The body is PetKit's own, captured through proxy mode the same day for a
cartridge it had never seen:

    {"result": {"packageInstallTime": 1797500313, "count": 0}}

`packageInstallTime` was the time of that FIRST request (to the second), and the
box copied it into its `packageInstall` state field at once and stopped asking.
It asked again after loading the bag (`package_over`) and got the same time
back; only then did a cleaning succeed. So the install time has to be stable
per cartridge, which is why it is remembered here rather than answered as "now".

A cartridge the box already holds an install time for (one PetKit approved
before this handler existed) keeps the box's own time and count.

`count` is the cartridge's bags-used count, which PetKit keeps on its side. We
answer the larger of what we last answered and what the box itself now reports
(`packageCount`) for the cartridge it is currently using, so a box that re-asks
after a reboot is never told to forget bags it has used. A cartridge we have
not seen starts at 0, as PetKit's answer did.

What this does NOT do is check the tag `secret`. PetKit presumably does — it is
how a genuine cartridge is told from a copy — and we have nothing to check it
against. Every cartridge is approved. The secret is never stored: it is a
credential of the cartridge, and nothing here needs it again.
"""
from __future__ import annotations

import logging
import time

from aiohttp import web

from petkit_local.http.handlers._common import no_device_response, request_device
from petkit_local.utils.coerce import to_int

log = logging.getLogger(__name__)

#: `Device.config` key: `{sn: {"installed": unix_s, "count": n}}`, plus which
#: serial was approved last under `CURRENT_KEY`.
PACKAGES_KEY = "packages"
CURRENT_KEY = "package_current"

#: Oldest cartridges are dropped past this many. One box uses a handful a year,
#: and only the current one is ever asked about again.
MAX_REMEMBERED = 20

#: A cartridge serial as the T6 sends it is 16 characters (`20260319BA122094`).
#: Anything much longer is not a serial and is not worth a registry write.
MAX_SN_LENGTH = 64


async def handle_package_auth(request: web.Request) -> web.Response:
    """Approve the cartridge named by `sn`, with a stable install time.

    Answers `{"result": {}}` — the reply the box has always had here and keeps
    asking after — when the caller is unknown or sends no usable serial.
    """
    device = request_device(request)
    sn = request.query.get("sn", "").strip()
    if device is None or not sn or len(sn) > MAX_SN_LENGTH:
        return no_device_response()

    now = int(time.time())
    packages = device.config.get(PACKAGES_KEY)
    if not isinstance(packages, dict):
        packages = {}

    entry = packages.get(sn)
    new = not isinstance(entry, dict)
    if new:
        entry = {"installed": _box_install_time(device, sn) or now, "count": 0}
        if entry["installed"] != now:
            # Approved before we answered this endpoint (by PetKit): the box's
            # count is this cartridge's, so it is current already.
            device.config[CURRENT_KEY] = sn

    installed = to_int(entry.get("installed"), now) or now
    count = max(to_int(entry.get("count"), 0) or 0, 0)
    if device.config.get(CURRENT_KEY) == sn:
        count = max(count, to_int(device.state.get("packageCount"), 0) or 0)

    changed = (new or installed != entry.get("installed") or count != entry.get("count")
               or device.config.get(CURRENT_KEY) != sn
               or not isinstance(device.config.get(PACKAGES_KEY), dict))
    if changed:
        packages.pop(sn, None)
        packages[sn] = {"installed": installed, "count": count}
        while len(packages) > MAX_REMEMBERED:
            packages.pop(next(iter(packages)))
        device.config[PACKAGES_KEY] = packages
        device.config[CURRENT_KEY] = sn
        registry = request.app.get("registry")
        if registry is not None:
            registry.mark_dirty()

    if new:
        log.info("Device %s installed bag cartridge %s — approved locally",
                 device.petkit_id, sn)

    return web.json_response(
        {"result": {"packageInstallTime": installed, "count": count}})


def _box_install_time(device, sn: str) -> int | None:
    """The install time the box itself holds for `sn`, if it already has one.

    A cartridge approved before this endpoint was answered here (by PetKit, in
    proxy mode or before the switch) is unknown to us, yet the box re-asks
    about it after every bag load. Answering "now" would move its install time,
    and answering count 0 would reset its bags-used count. The box reports both
    (`packageSn`, `packageInstall`) once it has them; a swap clears them first
    (`packageInstall: 0`), so a NEW cartridge never matches.
    """
    if str(device.state.get("packageSn") or "") != sn:
        return None
    installed = to_int(device.state.get("packageInstall"), 0) or 0
    return installed if installed > 0 else None
