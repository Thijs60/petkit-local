"""Stream a device's live `logcat` to us for as long as it is switched on.

**Why a stream.** A T6's logcat ring holds about three minutes. The device's own
log upload (`http/handlers/upload_log.py`) dumps that ring at most every five
minutes, so roughly half of every hour is never seen, and the half that is seen
arrives minutes late. Explaining one missed litter visit needs the seconds around
it: the scale (`weight_cal_loop`), the radar and the proximity sensor
(`app_radar_sensor_check`, `prox[n] ...`) and the visit logic
(`##Weight In`, `ADD MISSED disturb less lightest`) all narrate into logcat, from
the `ble` process that talks to the MCU. None of it reaches us any other way.

**Pull, not push.** `run_cmd` installs a busybox `nc` listener on the device,

    nc -ll -p 7777 -e /tmp/pk_logcat.sh

which hands every connection a fresh `logcat -v time`, and we connect OUT to it.
The other direction was ruled out twice over: the device API's middlewares read
every request body in full, so a never-ending POST would hang them, and the T6's
busybox `wget` has no `--post-*` at all. A raw listener of our own would need a
port the operator has to map. Confirmed on hardware (T6, fw 951, 2026-12-17):
the listener serves a second connection after the first closes, and a closed
connection leaves no `logcat` behind (it dies of SIGPIPE on its next write).

**What it exposes.** While it is on, anyone on the LAN who connects to port 7777
gets the device's log. That is why it is off until switched on, per device, and
why switching it off kills the listener rather than merely disconnecting.

**Reboots.** `/tmp` is tmpfs, so a reboot takes the listener with it. A refused
connection is read as "no listener" and the listener is reinstalled, at most once
per `install_interval`.

**Replay.** Every connection starts with logcat's whole ring, so a reconnect
would write the last few minutes twice. Lines received in the first moments of a
connection that are not newer than the last line already written are dropped.

**Files.** `{root}/{petkit_id}/YYYY-MM-DD_HH.log`, one per hour of OUR local
time, so the panel's viewer stays quick and retention can drop whole hours. The
lines themselves carry the device's clock, which is UTC on every Ingenic device
seen so far; each connection opens with a marker line giving our local time.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from petkit_local.devices.base import Device
from petkit_local.patchers.common import send_run_cmd

log = logging.getLogger(__name__)

#: `device.config` key: whether this device's log is streamed to us.
CONFIG_KEY = "log_stream_enabled"
#: The port the device listens on. Nothing on an Ingenic PetKit image uses it.
STREAM_PORT = 7777
#: The script `nc -e` runs per connection. In /tmp because /app is read-only.
SCRIPT_PATH = "/tmp/pk_logcat.sh"
#: Where each firmware family keeps logcat; the first that exists wins.
LOGCAT_PATHS = ("/usr/sbin/logcat", "/usr/bin/logcat", "/system/bin/logcat")

#: `MM-DD HH:MM:SS.mmm`, what `logcat -v time` starts every line with. Fixed
#: width, so two of them compare correctly as strings within one year.
_TS = re.compile(r"^\d\d-\d\d \d\d:\d\d:\d\d\.\d\d\d")
_TS_LEN = 18
#: How long after connecting a line may still be part of logcat's ring replay.
REPLAY_WINDOW_SEC = 3.0


def _listener_pattern(port: int) -> str:
    """An awk regex matching the listener's `ps` line but not the awk itself.

    `777[7]` matches `7777` in the listener's command line, while the command
    running the kill contains the literal `777[7]`, which it does not match.
    """
    p = str(port)
    return f"nc -ll -p {p[:-1]}[{p[-1]}]"


def _kill_listener(port: int) -> str:
    # busybox on a T6 has no pkill/pgrep ("applet not found"); ps + awk it is.
    return (f"kill $(ps | awk '/{_listener_pattern(port)}/ {{print $1}}') "
            f">/dev/null 2>&1")


def start_command(port: int = STREAM_PORT) -> str:
    """The shell line that (re)installs the listener.

    Kills any listener already there first, so a repeat never leaves two bound
    to the port. Every stream redirected: the process running `run_cmd` holds
    the device's cloud connections, and nothing of ours should write into them.

    The port is QUOTED in the `nc` call. The shell running this line shows up in
    `ps` with the line as its command, and an unquoted `nc -ll -p 7777` in it
    would match the kill's own pattern: the kill would take out the shell that
    was about to start the listener. `nc` itself sees the quotes removed.
    """
    loop = "; ".join(f'[ -x {p} ] && exec {p} -v time' for p in LOGCAT_PATHS)
    return (
        f"printf '%s\\n' '#!/bin/sh' '{loop}' 'echo petkit-local: no logcat here' "
        f"> {SCRIPT_PATH} && chmod +x {SCRIPT_PATH} && "
        f"{{ {_kill_listener(port)}; "
        f"nc -ll -p \"{port}\" -e {SCRIPT_PATH} </dev/null >/dev/null 2>&1 & }}"
    )


def stop_command(port: int = STREAM_PORT) -> str:
    """The shell line that removes the listener again."""
    return f"{_kill_listener(port)}; rm -f {SCRIPT_PATH}"


def stream_enabled(device: Device) -> bool:
    """Whether `device` should be streaming. Coerced: devices.json is hand-editable."""
    return device.config.get(CONFIG_KEY) is True


class ReplayFilter:
    """Drops logcat's ring replay at the start of each connection.

    Only inside `REPLAY_WINDOW_SEC` of a connection, and only lines that are
    not newer than the last one written. Outside that window everything is
    kept, so a device clock that jumps backwards (NTP, a year rollover) can
    never silence the stream — it can at worst repeat a few lines.
    """

    def __init__(self) -> None:
        self.last_ts = ""
        self._at_last: set[str] = set()
        self._replay_until = 0.0

    def begin(self, now: float) -> None:
        self._replay_until = now + REPLAY_WINDOW_SEC

    def seed(self, lines: list[str]) -> None:
        """Start from what an earlier run wrote: the lines sharing the newest
        timestamp on disk (`HourlyLogWriter.last_lines`).

        Without it an add-on restart (every deploy) writes the device's whole
        ring, the last few minutes, a second time. All of them, not just the
        last: a T6 logs a five-line status block under one millisecond.
        """
        if lines and _TS.match(lines[-1][:_TS_LEN]):
            self.last_ts = lines[-1][:_TS_LEN]
            self._at_last = set(lines)

    def keep(self, line: str, now: float) -> bool:
        ts = line[:_TS_LEN]
        if not _TS.match(ts):
            return True  # a continuation line, a marker: nothing to compare
        if now <= self._replay_until and self.last_ts and (
                ts < self.last_ts or (ts == self.last_ts and line in self._at_last)):
            return False
        if ts > self.last_ts:
            self.last_ts = ts
            self._at_last = set()
        if ts == self.last_ts:
            self._at_last.add(line)
        return True


class HourlyLogWriter:
    """Appends lines to `{root}/{petkit_id}/YYYY-MM-DD_HH.log`. Blocking."""

    def __init__(self, root: str, petkit_id: int) -> None:
        self.dir = os.path.join(root, str(petkit_id))
        self.path = ""
        self._fh: Any = None

    def _file_for(self, now: float) -> str:
        return os.path.join(self.dir, time.strftime("%Y-%m-%d_%H.log", time.localtime(now)))

    def last_lines(self) -> list[str]:
        """The logcat lines sharing the newest timestamp in this device's
        newest file, oldest first; [] when there is none."""
        try:
            names = sorted(n for n in os.listdir(self.dir) if n.endswith(".log"))
        except OSError:
            return []
        for name in reversed(names):
            try:
                with open(os.path.join(self.dir, name), "rb") as f:
                    f.seek(0, os.SEEK_END)
                    f.seek(max(0, f.tell() - 65536))
                    tail = f.read().decode("utf-8", "replace")
            except OSError:
                continue
            stamped = [ln for ln in tail.splitlines() if _TS.match(ln[:_TS_LEN])]
            if not stamped:
                continue
            ts = stamped[-1][:_TS_LEN]
            return [ln for ln in stamped if ln[:_TS_LEN] == ts]
        return []

    def write(self, text: str, now: float) -> None:
        path = self._file_for(now)
        if path != self.path:
            self.close()
            os.makedirs(self.dir, exist_ok=True)
            self._fh = open(path, "a", encoding="utf-8", errors="replace", newline="")
            self.path = path
        self._fh.write(text)
        self._fh.flush()

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
        self._fh = None
        self.path = ""


@dataclass
class StreamStatus:
    """What the panel shows about one device's stream."""
    state: str = "off"  # off | no_ip | connecting | installing | streaming | waiting
    since: float = 0.0
    last_line_at: float = 0.0
    lines: int = 0
    installs: int = 0
    last_install_at: float = 0.0
    error: str = ""
    file: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def view(self) -> dict[str, Any]:
        return {
            "state": self.state, "since": self.since,
            "last_line_at": self.last_line_at, "lines": self.lines,
            "installs": self.installs, "error": self.error,
            "file": os.path.basename(self.file) if self.file else "",
        }


class DeviceLogStreamer:
    """Keeps one connection per enabled device and writes what it says to disk.

    `supervise()` is the only long-lived task; it starts and stops one
    `_run(device)` task per device as the `CONFIG_KEY` flags change, so a
    panel toggle needs no restart. `set_enabled` does the same at once.
    """

    def __init__(self, registry: Any, root: str, bridge: Any = None, hub: Any = None, *,
                 port: int = STREAM_PORT, check_interval: float = 15.0,
                 connect_timeout: float = 5.0, idle_timeout: float = 120.0,
                 install_interval: float = 120.0, retry_delay: float = 10.0,
                 clock: Callable[[], float] = time.time) -> None:
        self.registry = registry
        self.root = root
        self.bridge = bridge
        self.hub = hub
        self.port = port
        self.check_interval = check_interval
        self.connect_timeout = connect_timeout
        self.idle_timeout = idle_timeout
        self.install_interval = install_interval
        self.retry_delay = retry_delay
        self.clock = clock
        self._tasks: dict[int, asyncio.Task[Any]] = {}
        self._status: dict[int, StreamStatus] = {}

    # -- panel-facing -------------------------------------------------------

    def status(self, petkit_id: int) -> dict[str, Any]:
        st = self._status.get(petkit_id)
        return st.view() if st else StreamStatus().view()

    async def set_enabled(self, device: Device, on: bool) -> None:
        """Switch one device on or off now, persisting the flag."""
        device.config[CONFIG_KEY] = bool(on)
        self.registry.save()
        if on:
            self._ensure_task(device)
            return
        await self._cancel(device.petkit_id)
        self._status[device.petkit_id] = StreamStatus()
        try:
            await send_run_cmd(device, stop_command(self.port), self.bridge)
        except Exception:
            log.warning("Log stream: could not ask device %d to stop its listener",
                        device.petkit_id, exc_info=True)
        self._narrate(device.petkit_id, "live log stream switched off")

    # -- lifecycle ----------------------------------------------------------

    async def supervise(self) -> None:
        try:
            while True:
                self.reconcile()
                await asyncio.sleep(self.check_interval)
        finally:
            for pid in list(self._tasks):
                await self._cancel(pid)

    def reconcile(self) -> None:
        """Start a task for every enabled device, cancel the rest."""
        wanted = {d.petkit_id: d for d in self.registry.all() if stream_enabled(d)}
        for dev in wanted.values():
            self._ensure_task(dev)
        for pid in list(self._tasks):
            if pid not in wanted:
                task = self._tasks.pop(pid)
                task.cancel()
                self._status[pid] = StreamStatus()

    def _ensure_task(self, device: Device) -> None:
        task = self._tasks.get(device.petkit_id)
        if task is None or task.done():
            self._tasks[device.petkit_id] = asyncio.create_task(
                self._run(device), name=f"log-stream-{device.petkit_id}")

    async def _cancel(self, pid: int) -> None:
        task = self._tasks.pop(pid, None)
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    # -- one device ---------------------------------------------------------

    async def _run(self, device: Device) -> None:
        pid = device.petkit_id
        st = self._status.setdefault(pid, StreamStatus())
        writer = HourlyLogWriter(self.root, pid)
        replay = ReplayFilter()
        replay.seed(await asyncio.to_thread(writer.last_lines))
        try:
            while True:
                ip = (device.state or {}).get("ip", "")
                if not ip:
                    self._set(st, "no_ip", "no IP address known for this device yet")
                    await asyncio.sleep(self.check_interval)
                    continue
                self._set(st, "connecting")
                try:
                    reader, conn = await asyncio.wait_for(
                        asyncio.open_connection(ip, self.port), self.connect_timeout)
                except ConnectionRefusedError:
                    await self._maybe_install(device, st, "nothing listening")
                    await asyncio.sleep(self.retry_delay)
                    continue
                except (OSError, asyncio.TimeoutError) as e:
                    if self._recently_seen(device):
                        await self._maybe_install(device, st, f"unreachable ({e or 'timeout'})")
                    else:
                        self._set(st, "waiting", "device offline")
                    await asyncio.sleep(self.retry_delay)
                    continue
                try:
                    await self._pump(device, st, reader, writer, replay)
                finally:
                    conn.close()
                await asyncio.sleep(1.0)
        finally:
            await asyncio.to_thread(writer.close)

    async def _pump(self, device: Device, st: StreamStatus, reader: asyncio.StreamReader,
                    writer: HourlyLogWriter, replay: ReplayFilter) -> None:
        now = self.clock()
        replay.begin(now)
        self._set(st, "streaming")
        st.since = now
        self._narrate(device.petkit_id, "live log stream connected")
        marker = time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(now))
        await asyncio.to_thread(
            writer.write, f"--- petkit-local: connected {marker} ---\n", now)
        tail = ""
        while True:
            try:
                chunk = await asyncio.wait_for(reader.read(65536), self.idle_timeout)
            except asyncio.TimeoutError:
                st.error = f"silent for {int(self.idle_timeout)}s, reconnecting"
                return
            if not chunk:
                st.error = "device closed the connection"
                self._narrate(device.petkit_id, "live log stream disconnected")
                return
            now = self.clock()
            text = tail + chunk.decode("utf-8", "replace")
            lines = text.split("\n")
            tail = lines.pop()
            kept = [ln.rstrip("\r") for ln in lines if replay.keep(ln.rstrip("\r"), now)]
            if not kept:
                continue
            await asyncio.to_thread(writer.write, "\n".join(kept) + "\n", now)
            st.lines += len(kept)
            st.last_line_at = now
            st.file = writer.path
            st.error = ""

    async def _maybe_install(self, device: Device, st: StreamStatus, why: str) -> None:
        now = self.clock()
        if st.last_install_at and now - st.last_install_at < self.install_interval:
            self._set(st, "waiting", f"{why}; listener installed recently, retrying")
            return
        self._set(st, "installing", why)
        st.last_install_at = now
        st.installs += 1
        try:
            how = await send_run_cmd(device, start_command(self.port), self.bridge)
        except Exception as e:  # never fatal: the next pass tries again
            st.error = f"could not send the start command: {e}"
            log.warning("Log stream: start command for device %d failed",
                        device.petkit_id, exc_info=True)
            return
        log.info("Log stream: installed listener on device %d via %s (%s)",
                 device.petkit_id, how, why)
        self._narrate(device.petkit_id, f"installing live log listener ({why})")

    def _recently_seen(self, device: Device) -> bool:
        if getattr(device, "mqtt_connected", False):
            return True
        last = max(float(getattr(device, "last_seen", 0) or 0),
                   float(getattr(device, "last_mqtt", 0) or 0))
        return self.clock() - last < 300

    @staticmethod
    def _set(st: StreamStatus, state: str, error: str = "") -> None:
        st.state = state
        st.error = error

    def _narrate(self, pid: int, summary: str) -> None:
        if self.hub is not None:
            try:
                self.hub.publish("devlog", pid, summary)
            except Exception:
                log.debug("hub publish failed", exc_info=True)
