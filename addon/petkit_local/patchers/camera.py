"""Local camera streaming patcher.

Replaces the Agora P2P client with a local HTTP video streamer (port 80, zero
auth) by bind-mounting one over the other, so the stock app_start.sh line
`./agora &` starts the local streamer instead. It reads frames from the same
POSIX shm `media` writes to, so it needs media running and nothing else.

Two programs can be that streamer:

* **pkstream**, ours (`web/static/bin/pkstream.c`), on the models in
  `PKSTREAM_DEVICE_TYPES`. Installed in the patch store.
* **tserver**, the firmware's own, everywhere else and wherever pkstream is
  missing or does not run. It leaks on every connection — a frame copy of
  30-40 KB and one more 2 MB mapping, neither ever freed: `avget_init` runs per
  viewer and its counterpart `avget_done` is an empty function. Measured on a
  T6 (fw 951, 68 MB RAM, 2026-12-22): a recorder reconnecting about once a
  minute cost it 15 MB in under six hours.

The boot wrapper picks (`common.BIND_MOUNT_TEMPLATES`), and pkstream itself
starts tserver when it does not recognise the firmware's video buffer.

**Never point Home Assistant's Generic Camera straight at the device.** HA's
`stream` component opens the URL with PyAV and `av.open()` segfaults inside
libav, killing the whole HA process. Put go2rtc in between; `STREAM_PATHS`
below records the evidence and the second reason for it.
"""
from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

from petkit_local.patchers.common import patched_file_path

if TYPE_CHECKING:  # pragma: no cover - typing only
    from petkit_local.devices.base import Device

log = logging.getLogger(__name__)

#: Our streamer's name in the patch store. The boot wrapper spells it out too.
PKSTREAM_NAME = "pkstream"
#: Models whose video buffer pkstream was read from and checked against. It
#: verifies the layout itself before serving, so another Ingenic model is
#: probably one line here — but only after somebody has watched it work there.
PKSTREAM_DEVICE_TYPES = frozenset({"t6"})
#: What the install command prints once the file is in place and has run.
PKSTREAM_INSTALLED = "PKSTREAM INSTALLED"
_PKSTREAM_LOCAL = os.path.join(
    os.path.dirname(__file__), "..", "web", "static", "bin", "pkstream-mipsel")


def pkstream_binary(device: Device) -> bytes | None:
    """The streamer to install on this device, or None to use its own."""
    if device.device_type not in PKSTREAM_DEVICE_TYPES:
        return None
    with open(_PKSTREAM_LOCAL, "rb") as f:
        return f.read()


def pkstream_install_command(download_base: str, device: Device, size: int) -> str:
    """Fetch pkstream, and put it in place only if it is whole and runs.

    Renamed over the old one rather than written into it: on a re-apply the old
    one is the running process's executable, which cannot be opened for writing.
    """
    path = patched_file_path(PKSTREAM_NAME, device)
    return (
        f'wget -q -O {path}.new "{download_base}/{PKSTREAM_NAME}" '
        f"&& [ $(wc -c < {path}.new) -eq {size} ] "
        f"&& chmod +x {path}.new && {path}.new --check "
        f"&& {{ sync; mv {path}.new {path}; }} && echo {PKSTREAM_INSTALLED} "
        f"|| rm -f {path}.new"
    )


#: What the device serves on port 80, whichever program does it. Measured
#: against tserver on a T5 on 2026-07-31; pkstream serves the same two:
#:
#: * `main.flv?audio=1` / `sub.flv?audio=1` — H.264 (1056² and 528²) plus AAC at
#:   16 kHz mono, verified over sustained reads both directly and through
#:   go2rtc. These are the ones to hand out.
#: * `main.ts` / `sub.ts` — dropped. They announce `sample_rate=0, channels=0`
#:   and list every stream twice, so nothing loads them. The FLV endpoints
#:   reported a valid `16000/1` every time they were sampled.
#: * The `audio` parameter is required, not optional — `sub.flv` with no query
#:   at all resets the connection.
#:
#: The PyAV segfault in the module docstring was observed twice, with and
#: without audio, so audio is not the trigger; it is not reproducible with
#: `av.open` in isolation, so it needs HA's threading context. go2rtc reads
#: this FLV and republishes clean RTSP.
#:
#: tserver also needs **seconds between connections**: opened back to back it
#: refuses the second, the same pair six seconds apart both succeed, and three
#: concurrent opens serve one and refuse two. So one long-lived reader in front
#: of it is not a nicety — it is what makes the camera usable for more than one
#: viewer.
#:
#: pkstream has no such cooldown and serves four viewers at once, but the models
#: on tserver do, so nothing here may count on that.
#:
#: These are paths rather than one URL because tserver answers the same stream on
#: every path it is given: `/snapshot.jpg`, `/jpeg` and `/cgi-bin/snapshot.cgi`
#: all return `video/x-flv` (pkstream answers 404). There is no still-image
#: endpoint to point anything at, which is why HA gets a URL for its own camera
#: stack rather than an MQTT camera entity fed with JPEGs.
STREAM_PATHS = {
    "flv": "main.flv?audio=1",
    "sub_flv": "sub.flv?audio=1",
}


def stream_urls(device: Device) -> dict[str, str]:
    """This device's local stream URLs, or `{}` when they would not answer.

    Gated on `state["streamAvailable"]` — the verdict of an actual probe, from
    `media/go2rtc.py::probe_stream` — and NOT on `config["active_patchers"]`.
    That distinction is the point: `active_patchers` is what we recorded, and a
    factory reset or an app OTA wipes /system and the patch with it while our
    JSON still says applied. Equally, a device could be serving a stream nobody
    recorded. Publishing a URL that then refuses the connection is worse than
    publishing none — it reads as a broken camera rather than as a patch that
    was never applied.

    The IP is checked too, because it only ever arrives in a state report, so a
    device we have not heard from has no address to build.
    """
    ip = (device.state or {}).get("ip", "")
    if not ip or not (device.state or {}).get("streamAvailable"):
        return {}
    return {name: f"http://{ip}/{path}" for name, path in STREAM_PATHS.items()}


PATCHER_INFO = {
    "id": "camera",
    "name": "Local Camera Streaming",
    "description": (
        "Replaces the Agora cloud video streaming client with a local HTTP "
        "video server. This gives you direct LAN access to the camera feed "
        "without going through PetKit's cloud.\n\n"
        "Once applied, the add-on's bundled go2rtc republishes the feed as RTSP "
        "and the URL to use appears above - that is the one to give Home "
        "Assistant's Generic Camera, and it is also the Camera Stream URL "
        "sensor.\n\n"
        "The device's own addresses are listed too, for VLC or your own tooling. "
        "Do NOT give those to Home Assistant: its stream component opens them "
        "with PyAV, which segfaults inside libav and restarts the whole of HA. "
        "go2rtc exists here to stand between the two, and it also spares "
        "the device a connection per viewer by keeping just one open.\n\n"
        "What it does: bind-mounts a video server over /app/bin/agora, so the "
        "stock startup line './agora &' launches it instead. On a Purobot Ultra "
        "that is petkit-local's own server, one 83 KB file on the device; on "
        "other models, or if ours is missing or does not run, it is the "
        "firmware's own, tserver. Removing the patch and rebooting restores "
        "Agora exactly.\n\n"
        "Why not tserver everywhere: it loses 30-40 KB of memory on every new "
        "connection. Watching now and then does no harm, but a recorder that "
        "reconnects often can use up a device's memory in hours. If you applied "
        "this patch to a Purobot Ultra before our server existed, apply it again "
        "to get it.\n\n"
        "Known side effect: the firmware watchdog logs 'kill agora' and 'reboot "
        "agora' once a minute, because neither server reports to it the way "
        "Agora did. Both ignore the signal it sends, so nothing is restarted.\n\n"
        "The PetKit app's live view will stop working - use the RTSP URL above "
        "instead.\n\n"
        "One rough edge with tserver: it needs a few seconds between connections, so "
        "reopening the stream immediately after closing it can fail once. "
        "Waiting a moment and retrying works, and normal viewing does not hit "
        "it."
    ),
    # Only on the models that get pkstream; `rm -f` on the others is harmless.
    "files": [PKSTREAM_NAME],
    "arch": None,
    # Conservative UI figure: what to tell the user BEFORE we know the model.
    # pkstream, the wrapper every patcher rewrites, and margin.
    "needs_bytes": 196608,
}
