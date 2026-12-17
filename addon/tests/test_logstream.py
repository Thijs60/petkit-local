"""Live device-log streaming (`patchers/logstream.py`) and its panel surface.

The device side was tried on a real T6 (fw 951) before any of this was written:
busybox `nc -ll -p 7777 -e script` serves a fresh `logcat` per connection, a
second start leaves exactly one listener, and a closed connection leaves no
`logcat` behind. These tests pin the add-on side.
"""
from __future__ import annotations

import asyncio
import os
import re
import socket
import tempfile
import time
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from petkit_local.devices.registry import DeviceRegistry
from petkit_local.media.retention import RetentionConfig, sweep_directory
from petkit_local.patchers import logstream
from petkit_local.patchers.logstream import (
    CONFIG_KEY, DeviceLogStreamer, HourlyLogWriter, ReplayFilter, start_command, stop_command,
)
from petkit_local.web.hub import EventHub
from petkit_local.web.panel import create_panel_app

LISTENER_PS_LINE = "22167 root      3104 S    nc -ll -p 7777 -e /tmp/pk_logcat.sh"


def _awk_regex(cmd: str) -> str:
    m = re.search(r"awk '/(.+?)/ \{print \$1\}'", cmd)
    assert m, cmd
    return m.group(1)


# --- the shell lines --------------------------------------------------------

def test_the_kill_pattern_finds_the_listener():
    assert re.search(_awk_regex(stop_command()), LISTENER_PS_LINE)


def test_the_kill_pattern_never_matches_the_shell_running_the_start_line():
    """The shell running `run_cmd` shows the whole line in `ps`. If the kill
    matched it, the start line would kill itself before starting nc."""
    cmd = start_command()
    assert not re.search(_awk_regex(cmd), cmd)
    assert not re.search(_awk_regex(cmd), "sh -c " + cmd)


def test_the_start_line_replaces_rather_than_adds_a_listener():
    cmd = start_command()
    assert cmd.index("kill $(ps") < cmd.index('nc -ll -p "7777"')
    assert cmd.rstrip().endswith("& }"), "nc must be backgrounded or run_cmd blocks"
    for path in logstream.LOGCAT_PATHS:
        assert f"exec {path} -v time" in cmd


def test_stop_removes_the_listener_and_its_script():
    cmd = stop_command()
    assert "kill $(ps" in cmd and f"rm -f {logstream.SCRIPT_PATH}" in cmd


# --- replay filter ----------------------------------------------------------

L1 = "12-17 22:29:20.272 I/ble     (  170): one"
L2 = "12-17 22:29:21.000 I/ble     (  170): two"
L2b = "12-17 22:29:21.000 I/ble     (  170): two-and-a-half"
L3 = "12-17 22:29:22.000 I/ble     (  170): three"


def test_the_ring_replay_after_a_reconnect_is_not_written_twice():
    f = ReplayFilter()
    f.begin(0.0)
    assert [x for x in (L1, L2) if f.keep(x, 0.1)] == [L1, L2]
    f.begin(100.0)  # reconnect: logcat replays its ring first
    assert [x for x in (L1, L2, L2b, L3) if f.keep(x, 100.1)] == [L2b, L3]


def test_after_the_replay_window_nothing_is_dropped():
    """A clock that jumps back (NTP, New Year) may repeat a few lines, never
    silence the stream."""
    f = ReplayFilter()
    f.begin(0.0)
    f.keep(L3, 0.1)
    assert f.keep("01-01 00:00:01.000 I/ble     (  170): new year", 10.0)
    assert f.keep(L1, 10.0)


def test_a_restart_resumes_after_the_last_lines_on_disk(tmp_path):
    """Seen on a real T6: its status block is five lines under one millisecond,
    and remembering only the very last one wrote the other four twice."""
    w = HourlyLogWriter(str(tmp_path), 7)
    w.write(f"{L1}\n{L2b}\n{L2}\n--- petkit-local: connected ---\n", time.time())
    w.close()
    assert HourlyLogWriter(str(tmp_path), 7).last_lines() == [L2b, L2]
    f = ReplayFilter()
    f.seed(HourlyLogWriter(str(tmp_path), 7).last_lines())
    f.begin(0.0)
    assert [x for x in (L1, L2b, L2, L3) if f.keep(x, 0.1)] == [L3]


def test_a_device_with_no_files_yet_has_no_last_lines(tmp_path):
    assert HourlyLogWriter(str(tmp_path), 7).last_lines() == []


def test_lines_without_a_timestamp_are_always_kept():
    f = ReplayFilter()
    f.begin(0.0)
    f.keep(L3, 0.1)
    f.begin(5.0)
    assert f.keep("--------- beginning of main", 5.1)


# --- hourly files -----------------------------------------------------------

def test_files_roll_over_on_the_local_hour(tmp_path):
    w = HourlyLogWriter(str(tmp_path), 42)
    t0 = time.mktime((2026, 12, 18, 7, 59, 59, 0, 0, -1))
    w.write("a\n", t0)
    w.write("b\n", t0 + 2)
    w.close()
    d = tmp_path / "42"
    assert (d / "2026-12-18_07.log").read_text() == "a\n"
    assert (d / "2026-12-18_08.log").read_text() == "b\n"


# --- the streamer against a fake device -------------------------------------

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _registry(device_type="t6"):
    reg = DeviceRegistry()
    dev = reg.get_or_create(petkit_id=7, device_type=device_type, serial_number="SN")
    reg.save = lambda: None  # no devices.json in a test
    return reg, dev


async def _wait_for(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        await asyncio.sleep(0.02)
    return False


async def test_a_stream_is_written_to_disk_and_a_reconnect_does_not_duplicate(tmp_path):
    port = _free_port()
    sessions = []

    async def device(reader, writer):
        # Every connection starts with the ring, like logcat does.
        ring = [L1, L2] if not sessions else [L1, L2, L3]
        sessions.append(1)
        writer.write(("\n".join(ring) + "\n").encode())
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(device, "127.0.0.1", port)
    reg, dev = _registry()
    dev.state["ip"] = "127.0.0.1"
    dev.config[CONFIG_KEY] = True
    hub = EventHub()
    s = DeviceLogStreamer(reg, str(tmp_path), hub=hub, port=port, retry_delay=0.05)
    try:
        s.reconcile()
        assert await _wait_for(lambda: len(sessions) >= 2 and s.status(7)["lines"] >= 3)
    finally:
        await s._cancel(7)
        server.close()
        await server.wait_closed()
    files = list((tmp_path / "7").iterdir())
    text = "".join(f.read_text() for f in files)
    body = [ln for ln in text.splitlines() if not ln.startswith("--- petkit-local")]
    assert body.count(L1) == 1 and body.count(L2) == 1 and body.count(L3) == 1
    assert "--- petkit-local: connected" in text
    assert any(e["kind"] == "devlog" for e in hub.recent(20))


async def test_nothing_listening_installs_the_listener_but_not_on_every_retry(tmp_path, monkeypatch):
    sent = []

    async def fake_run_cmd(device, command, bridge=None):
        sent.append(command)
        return "mqtt"

    monkeypatch.setattr(logstream, "send_run_cmd", fake_run_cmd)
    reg, dev = _registry()
    dev.state["ip"] = "127.0.0.1"
    dev.config[CONFIG_KEY] = True
    s = DeviceLogStreamer(reg, str(tmp_path), port=_free_port(), retry_delay=0.02,
                          install_interval=3600)
    try:
        s.reconcile()
        assert await _wait_for(lambda: s.status(7)["state"] == "waiting")
        await asyncio.sleep(0.2)  # several more refused connections
    finally:
        await s._cancel(7)
    assert sent == [start_command(s.port)]
    assert s.status(7)["installs"] == 1


async def test_a_device_with_no_ip_waits_instead_of_guessing(tmp_path):
    reg, dev = _registry()
    dev.config[CONFIG_KEY] = True
    s = DeviceLogStreamer(reg, str(tmp_path), check_interval=0.05)
    try:
        s.reconcile()
        assert await _wait_for(lambda: s.status(7)["state"] == "no_ip")
    finally:
        await s._cancel(7)


async def test_switching_off_stops_the_task_and_removes_the_listener(tmp_path, monkeypatch):
    sent = []

    async def fake_run_cmd(device, command, bridge=None):
        sent.append(command)
        return "mqtt"

    monkeypatch.setattr(logstream, "send_run_cmd", fake_run_cmd)
    reg, dev = _registry()
    s = DeviceLogStreamer(reg, str(tmp_path), check_interval=0.05)
    await s.set_enabled(dev, True)
    assert dev.config[CONFIG_KEY] is True and 7 in s._tasks
    await s.set_enabled(dev, False)
    assert dev.config[CONFIG_KEY] is False and 7 not in s._tasks
    assert sent[-1] == stop_command(s.port)
    assert s.status(7)["state"] == "off"


def test_only_a_literal_true_switches_it_on():
    """devices.json is hand-editable; a stray "false" string must not stream."""
    reg, dev = _registry()
    dev.config[CONFIG_KEY] = "false"
    assert not logstream.stream_enabled(dev)


# --- panel ------------------------------------------------------------------

class _FakeStreamer:
    def __init__(self):
        self.calls = []

    def status(self, pid):
        return {"state": "streaming", "lines": 3}

    async def set_enabled(self, device, on):
        self.calls.append((device.petkit_id, on))
        device.config[CONFIG_KEY] = on


def _panel(tmp, device_type="t6"):
    reg = DeviceRegistry()
    reg.save = lambda: None
    dev = reg.get_or_create(petkit_id=7, device_type=device_type, serial_number="SN")
    log_root = str(Path(tmp) / "devicelogs")
    stream_root = str(Path(tmp) / "devicestreams")
    os.makedirs(log_root)
    os.makedirs(stream_root)
    cfg = {"api_url": "http://x/6/", "capture": False, "capture_dir": "/nope",
           "data_dir": tmp, "device_log_root": log_root,
           "device_stream_root": stream_root,
           "bucket_endpoint": "https://192.0.2.199:9000"}
    app = create_panel_app(reg, None, EventHub(), cfg, bridge=None)
    streamer = _FakeStreamer()
    app["log_streamer"] = streamer
    return app, dev, streamer, log_root, stream_root


async def _client(app):
    c = TestClient(TestServer(app))
    await c.start_server()
    return c


async def test_the_panel_switches_the_stream_and_reports_it():
    with tempfile.TemporaryDirectory() as tmp:
        app, dev, streamer, _l, _s = _panel(tmp)
        c = await _client(app)
        try:
            r = await c.post("/api/devices/7/logs", json={"log_stream_enabled": True})
            body = await r.json()
            assert r.status == 200
            assert streamer.calls == [(7, True)]
            assert body["log_stream_enabled"] is True
            assert body["stream_supported"] is True
            assert body["stream"] == {"state": "streaming", "lines": 3}
        finally:
            await c.close()


async def test_a_device_without_a_camera_cannot_be_switched_on():
    """Only the Linux camera devices are known to have a logcat to stream."""
    with tempfile.TemporaryDirectory() as tmp:
        app, _dev, streamer, _l, _s = _panel(tmp, device_type="d4")
        c = await _client(app)
        try:
            r = await c.post("/api/devices/7/logs", json={"log_stream_enabled": True})
            assert r.status == 400
            assert streamer.calls == []
            assert (await (await c.get("/api/devices/7/logs")).json())["stream_supported"] is False
        finally:
            await c.close()


async def test_stream_hours_are_listed_and_read_beside_uploaded_logs():
    with tempfile.TemporaryDirectory() as tmp:
        app, dev, _streamer, log_root, stream_root = _panel(tmp)
        dev.config[CONFIG_KEY] = True
        (Path(log_root) / "7").mkdir()
        (Path(log_root) / "7" / "7_devRun.log").write_text("uploaded\n")
        (Path(stream_root) / "7").mkdir()
        (Path(stream_root) / "7" / "2026-12-18_07.log").write_text(L1 + "\n" + L2 + "\n")
        c = await _client(app)
        try:
            listing = await (await c.get("/api/devicelogs")).json()
            rels = {f["rel"]: f for f in listing["files"]}
            assert "7/7_devRun.log" in rels and not rels["7/7_devRun.log"]["live"]
            live = rels["live/7/2026-12-18_07.log"]
            assert live["live"] and live["device"] == 7
            assert listing["stream_devices"] == [7]
            body = await (await c.get("/api/devicelogs/live/7/2026-12-18_07.log?q=two")).json()
            assert [ln for _n, ln in body["lines"]] == [L2]
            # The prefix cannot be used to walk out of the stream root.
            r = await c.get("/api/devicelogs/live/..%2F..%2Fdevicelogs%2F7%2F7_devRun.log")
            assert r.status == 404
        finally:
            await c.close()


# --- retention --------------------------------------------------------------

async def test_retention_keeps_the_hour_being_written(tmp_path):
    d = tmp_path / "7"
    d.mkdir()
    old, current = d / "old.log", d / "current.log"
    old.write_text("x" * 10)
    current.write_text("y" * 10)
    now = time.time()
    os.utime(old, (now - 20 * 86400, now - 20 * 86400))
    cfg = RetentionConfig()
    summary = await sweep_directory(str(tmp_path), "deviceLogStream", cfg, now,
                                    min_age=logstream_min_age())
    assert summary["deleted"] == 1
    assert not old.exists() and current.exists()


def logstream_min_age():
    from petkit_local.media.retention import DEVICE_STREAM_MIN_AGE_SEC
    return DEVICE_STREAM_MIN_AGE_SEC


@pytest.mark.parametrize("key", ["deviceLogStream"])
def test_the_stream_has_its_own_retention_budget(key):
    cfg = RetentionConfig()
    assert cfg.max_age_sec(key) == 14 * 86400
    assert cfg.max_bytes(key) == 1024 * 1024 * 1024
