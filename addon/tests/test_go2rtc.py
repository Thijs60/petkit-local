"""The camera sidecar: config generation, the probe, and the child process."""
import asyncio

import pytest
import yaml
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from petkit_local.devices.base import Device
from petkit_local.devices.registry import DeviceRegistry
from petkit_local.media import go2rtc as g


@pytest.fixture(autouse=True)
def _binary_present(monkeypatch):
    """`have_go2rtc` memoises, so pin it rather than letting one test's answer
    leak into the next."""
    monkeypatch.setattr(g, "_have_go2rtc_cache", True)
    yield
    g._have_go2rtc_cache = None


def _registry(*devices):
    reg = DeviceRegistry()
    for d in devices:
        reg._devices[d.petkit_id] = d
    return reg


def _cam(petkit_id=1, ip="192.0.2.10", available=True):
    d = Device(device_type="t5", petkit_id=petkit_id, serial_number=f"SN{petkit_id}")
    if ip:
        d.state["ip"] = ip
    if available:
        d.state[g.STREAM_AVAILABLE] = True
    return d


def _sidecar(reg, tmp_path):
    return g.Go2rtc(reg, data_dir=str(tmp_path))


# --- config generation ------------------------------------------------------

def test_no_streams_when_nothing_is_confirmed(tmp_path):
    assert _sidecar(_registry(), tmp_path).desired_streams() == {}
    assert _sidecar(_registry(_cam(available=False)), tmp_path).desired_streams() == {}
    assert _sidecar(_registry(_cam(ip="")), tmp_path).desired_streams() == {}


def test_a_stream_per_confirmed_camera(tmp_path):
    s = _sidecar(_registry(_cam(1), _cam(2, ip="192.0.2.11")), tmp_path)
    assert s.desired_streams() == {
        "1": "http://192.0.2.10/main.flv?audio=1",
        "2": "http://192.0.2.11/main.flv?audio=1",
    }


def test_the_stream_name_is_the_petkit_id():
    """The RTSP path ends up in the user's camera config, so it has to be the
    one identifier that is stable and not the owner's to rename."""
    assert g.stream_name(_cam(30020324)) == "30020324"


def test_the_rendered_config_binds_where_we_intend():
    out = g.render_config({"1": "http://d/main.flv?audio=1"}, "/data/go2rtc.log")
    assert f"listen: ':{g.RTSP_PORT}'" in out
    # The API is loopback-only and WebRTC is off outright: an RTSP source needs
    # neither, and both would be surface for nothing.
    assert "127.0.0.1:1984" in out
    assert "webrtc:\n  listen: ''" in out
    assert "  1: http://d/main.flv?audio=1" in out


def test_an_empty_stream_set_still_renders_valid_yaml():
    assert "streams:\n  {}" in g.render_config({}, "/data/go2rtc.log")


def test_without_a_password_the_stream_stays_open_as_before():
    out = g.render_config({"1": "http://d/main.flv"}, "/data/go2rtc.log")
    assert "username" not in out and "password" not in out
    assert g.rtsp_url(_cam(7), "nas") == f"rtsp://nas:{g.RTSP_PORT}/7"


def test_a_password_guards_the_rtsp_listener_and_rides_in_the_url():
    """`--rtsp-auth`: go2rtc demands the credentials, and the URL Home
    Assistant is given carries them — the form its Generic Camera accepts."""
    out = yaml.safe_load(g.render_config({"1": "http://d/main.flv"}, "/data/go2rtc.log",
                                         rtsp_password="s3cr-t_x"))
    assert out["rtsp"] == {"listen": f":{g.RTSP_PORT}", "username": g.RTSP_USER,
                           "password": "s3cr-t_x"}
    # Only RTSP: the API stays loopback-only and credential-free.
    assert out["api"] == {"listen": "127.0.0.1:1984"}
    assert g.rtsp_url(_cam(7), "nas", "s3cr-t_x") == \
        f"rtsp://{g.RTSP_USER}:s3cr-t_x@nas:{g.RTSP_PORT}/7"
    # A hand-picked password with URL-special characters is quoted.
    assert "p%40ss%3Aw%2Fd@" in g.rtsp_url(_cam(7), "nas", "p@ss:w/d")


def test_the_sidecar_hands_out_the_url_with_its_password(tmp_path, monkeypatch):
    cam = _cam()
    side = g.Go2rtc(_registry(cam), data_dir=str(tmp_path), rtsp_password="pw")
    monkeypatch.setattr(g.Go2rtc, "running", property(lambda self: True))
    monkeypatch.setattr(g, "advertised_host", lambda: "nas")
    assert side.stream_url_for(cam).startswith(f"rtsp://{g.RTSP_USER}:pw@nas:")


def test_wanted_needs_both_the_binary_and_a_camera(tmp_path, monkeypatch):
    assert _sidecar(_registry(_cam()), tmp_path).wanted() is True
    assert _sidecar(_registry(), tmp_path).wanted() is False
    monkeypatch.setattr(g, "_have_go2rtc_cache", False)
    assert _sidecar(_registry(_cam()), tmp_path).wanted() is False


# --- the probe --------------------------------------------------------------

async def _serving(body, status=200):
    async def handler(request):
        return web.Response(body=body, status=status)

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handler)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client, f"127.0.0.1:{client.server.port}"


async def test_the_probe_accepts_an_flv_stream():
    client, addr = await _serving(g.FLV_SIGNATURE + b"\x00" * 64)
    try:
        assert await g.probe_stream(addr) is True
    finally:
        await client.close()


async def test_an_open_port_is_not_a_stream():
    """The reason the probe reads bytes at all: something else could be
    listening on 80, and a 200 proves nothing about what it serves."""
    client, addr = await _serving(b"<html>hello</html>")
    try:
        assert await g.probe_stream(addr) is False
    finally:
        await client.close()


async def test_a_non_200_is_not_a_stream():
    client, addr = await _serving(g.FLV_SIGNATURE, status=404)
    try:
        assert await g.probe_stream(addr) is False
    finally:
        await client.close()


async def test_a_refused_connection_is_an_answer_not_an_exception():
    """Port 1 is reserved and never listening. Every probe failure has to be
    'no stream' — this runs on a timer and must not take the supervisor down."""
    assert await g.probe_stream("127.0.0.1:1") is False


async def test_no_ip_is_no_stream():
    assert await g.probe_stream("") is False


async def test_the_probe_answer_is_cached(tmp_path, monkeypatch):
    """Probing costs one of the device's connections and tserver only reliably
    has one, so the same question must not be asked every pass."""
    calls = []

    async def counting(ip, *a, **kw):
        calls.append(ip)
        return True

    monkeypatch.setattr(g, "probe_stream", counting)
    s = _sidecar(_registry(_cam(available=False)), tmp_path)
    await s.refresh_probes()
    await s.refresh_probes()
    assert len(calls) == 1


class _Alive:
    returncode = None


async def test_probing_is_skipped_for_a_stream_someone_is_watching(tmp_path, monkeypatch):
    """go2rtc holds that device's only connection while a viewer is attached, so
    probing would take the slot and come back saying there is no stream."""
    calls = []

    async def counting(ip, *a, **kw):
        calls.append(ip)
        return True

    async def watched(self):
        return {"1"}

    monkeypatch.setattr(g, "probe_stream", counting)
    monkeypatch.setattr(g.Go2rtc, "_watched_streams", watched)
    s = _sidecar(_registry(_cam()), tmp_path)
    s._proc = _Alive()

    await s.refresh_probes()
    assert calls == []


async def test_probing_continues_while_go2rtc_runs_with_nobody_watching(tmp_path, monkeypatch):
    """The gap this closes: go2rtc stays up for as long as any camera is
    configured, but only dials the device while someone watches. Treating
    'process alive' as 'connection held' would suspend probing forever, and a
    device that quietly stopped serving would keep its URL advertised."""
    calls = []

    async def counting(ip, *a, **kw):
        calls.append(ip)
        return False

    async def nobody(self):
        return set()

    monkeypatch.setattr(g, "probe_stream", counting)
    monkeypatch.setattr(g.Go2rtc, "_watched_streams", nobody)
    d = _cam()
    s = _sidecar(_registry(d), tmp_path)
    s._proc = _Alive()

    await s.refresh_probes()
    assert calls == ["192.0.2.10"]


async def test_an_unreachable_go2rtc_api_suspends_probing_rather_than_guessing(tmp_path, monkeypatch):
    """Skipping a probe only delays a verdict; stealing a live viewer's
    connection breaks it. So 'cannot tell' errs towards not probing."""
    s = _sidecar(_registry(_cam()), tmp_path)
    s._proc = _Alive()
    assert await s._watched_streams() == {"1"}


class _Clock:
    """`time.monotonic` under the test's control."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _scripted(monkeypatch, answers):
    """Make `probe_stream` return `answers` in order; returns the call log."""
    calls = []
    it = iter(answers)

    async def probe(ip, *a, **kw):
        calls.append(ip)
        return next(it)

    monkeypatch.setattr(g, "probe_stream", probe)
    return calls


async def test_one_missed_probe_does_not_withdraw_a_stream(tmp_path, monkeypatch):
    """The 18:16 incident on a T6: its app restarted after a toilet visit, one
    probe landed in that window, and the stream left go2rtc for ten minutes."""
    _scripted(monkeypatch, [False])
    d = _cam()
    s = _sidecar(_registry(d), tmp_path)
    await s.refresh_probes()
    assert d.state[g.STREAM_AVAILABLE] is True


async def test_a_miss_is_asked_again_soon_not_after_the_long_ttl(tmp_path, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(g.time, "monotonic", clock)
    calls = _scripted(monkeypatch, [False, True])
    s = _sidecar(_registry(_cam()), tmp_path)

    await s.refresh_probes()
    clock.now += g.PROBE_RETRY_SECONDS - 1
    await s.refresh_probes()
    assert len(calls) == 1
    clock.now += 1
    await s.refresh_probes()
    assert len(calls) == 2


async def test_a_stream_is_withdrawn_only_after_misses_in_a_row(tmp_path, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(g.time, "monotonic", clock)
    n = g.PROBE_MISSES_TO_WITHDRAW
    _scripted(monkeypatch, [False] * n)
    d = _cam()
    s = _sidecar(_registry(d), tmp_path)

    for _ in range(n - 1):
        await s.refresh_probes()
        clock.now += g.PROBE_RETRY_SECONDS
    assert d.state[g.STREAM_AVAILABLE] is True
    await s.refresh_probes()
    assert g.STREAM_AVAILABLE not in d.state


async def test_a_hit_resets_the_miss_count(tmp_path, monkeypatch):
    """Misses must be CONSECUTIVE: a device that flickers but keeps coming back
    is serving a stream, and withdrawing it would restart go2rtc for nothing."""
    clock = _Clock()
    monkeypatch.setattr(g.time, "monotonic", clock)
    n = g.PROBE_MISSES_TO_WITHDRAW
    _scripted(monkeypatch, [False] * (n - 1) + [True] + [False] * (n - 1))
    d = _cam()
    s = _sidecar(_registry(d), tmp_path)

    for _ in range(2 * n - 1):
        await s.refresh_probes()
        clock.now += g.PROBE_TTL_SECONDS  # past either deadline
    assert d.state[g.STREAM_AVAILABLE] is True


async def test_a_hit_restores_a_withdrawn_stream_at_once(tmp_path, monkeypatch):
    _scripted(monkeypatch, [True])
    d = _cam(available=False)
    s = _sidecar(_registry(d), tmp_path)
    await s.refresh_probes()
    assert d.state[g.STREAM_AVAILABLE] is True


async def test_a_camera_never_seen_streaming_stays_unavailable_on_a_miss(tmp_path, monkeypatch):
    _scripted(monkeypatch, [False])
    d = _cam(available=False)
    s = _sidecar(_registry(d), tmp_path)
    await s.refresh_probes()
    assert g.STREAM_AVAILABLE not in d.state


# --- the child process ------------------------------------------------------

async def test_stop_is_idempotent_and_safe_before_any_start(tmp_path):
    s = _sidecar(_registry(), tmp_path)
    await s.stop()
    await s.stop()
    assert s.running is False


async def test_a_missing_binary_degrades_instead_of_raising(tmp_path, monkeypatch):
    """Same contract as ffmpeg: the add-on keeps running without it."""
    s = _sidecar(_registry(_cam()), tmp_path)
    monkeypatch.setattr(g.asyncio, "create_subprocess_exec",
                        lambda *a, **kw: (_ for _ in ()).throw(OSError("nope")))
    await s.reconcile()
    assert s.running is False


async def test_the_child_is_killed_when_the_supervisor_is_cancelled(tmp_path, monkeypatch):
    """An orphaned go2rtc would hold both the RTSP port and the device's one
    connection past our exit."""
    started = asyncio.Event()
    spawned = []
    # Bind the real one first: the patch below replaces the module attribute,
    # so a fake that reached for it by name would call itself.
    real_exec = asyncio.create_subprocess_exec

    async def fake_exec(*args, **kwargs):
        proc = await real_exec("sleep", "300", stdout=asyncio.subprocess.DEVNULL,
                               stderr=asyncio.subprocess.DEVNULL)
        # Capture here and signal AFTER: `_start` only assigns `self._proc` once
        # this returns, so signalling first would race the assignment.
        spawned.append(proc)
        started.set()
        return proc

    async def _confirmed(ip, *a, **kw):
        return True

    monkeypatch.setattr(g, "probe_stream", _confirmed)
    monkeypatch.setattr(g.asyncio, "create_subprocess_exec", fake_exec)
    s = _sidecar(_registry(_cam()), tmp_path)
    task = asyncio.create_task(s.supervise())
    await asyncio.wait_for(started.wait(), 5)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert spawned and spawned[0].returncode is not None, "go2rtc was left running"


async def test_the_config_is_only_rewritten_when_the_stream_set_changes(tmp_path, monkeypatch):
    """A restart drops every viewer, so it must not happen on a timer."""
    execs = []
    real_exec = asyncio.create_subprocess_exec

    async def fake_exec(*args, **kwargs):
        execs.append(args)
        return await real_exec("sleep", "300", stdout=asyncio.subprocess.DEVNULL,
                               stderr=asyncio.subprocess.DEVNULL)

    monkeypatch.setattr(g.asyncio, "create_subprocess_exec", fake_exec)
    s = _sidecar(_registry(_cam()), tmp_path)
    try:
        await s.reconcile()
        await s.reconcile()
        await s.reconcile()
        assert len(execs) == 1
    finally:
        await s.stop()


# --- warm-up ------------------------------------------------------------------

async def _fake_go2rtc(monkeypatch):
    """A go2rtc API whose MP4 stream sends a chunk every 10 ms until the client
    goes, recording which streams were opened and which are open now."""
    opened, open_now = [], set()

    async def stream(request):
        name = request.query["src"]
        opened.append(name)
        open_now.add(name)
        resp = web.StreamResponse()
        await resp.prepare(request)
        try:
            while True:
                await resp.write(b"\x00" * 64)
                await asyncio.sleep(0.01)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            open_now.discard(name)
        return resp

    app = web.Application()
    app.router.add_get("/api/stream.mp4", stream)
    server = TestServer(app)
    await server.start_server()
    monkeypatch.setattr(g, "API_ADDR", f"{server.host}:{server.port}")
    return server, opened, open_now


async def test_warming_holds_the_stream_open_and_cooling_lets_go(tmp_path, monkeypatch):
    server, opened, open_now = await _fake_go2rtc(monkeypatch)
    try:
        litter, feeder = _cam(1), _cam(2, ip="192.0.2.11")
        s = _sidecar(_registry(litter, feeder), tmp_path)
        s._proc = _Alive()
        assert s.warm(litter, 30) and s.warm(feeder, 30)
        await asyncio.sleep(0.2)
        assert open_now == {"1", "2"} and s.warm_streams() == {"1", "2"}

        # The litter box is opened: only its stream is still needed.
        s.cool(keep=litter)
        await asyncio.sleep(0.2)
        assert s.warm_streams() == {"1"}

        # Asking again while held extends it rather than dialling twice.
        assert s.warm(litter, 30)
        await asyncio.sleep(0.1)
        assert opened.count("1") == 1

        s._proc = None  # stop() lets go of every hold before the child
        await s.stop()
        await asyncio.sleep(0.05)
        assert s.warm_streams() == set()
    finally:
        await server.close()


async def test_a_hold_ends_by_itself(tmp_path, monkeypatch):
    server, _, _ = await _fake_go2rtc(monkeypatch)
    try:
        cam = _cam()
        s = _sidecar(_registry(cam), tmp_path)
        s._proc = _Alive()
        assert s.warm(cam, 0.05)  # clamped to the 1 s minimum
        await asyncio.sleep(1.4)
        assert s.warm_streams() == set()
    finally:
        await server.close()


def test_nothing_to_warm_without_a_confirmed_stream(tmp_path):
    cam = _cam(available=False)
    s = _sidecar(_registry(cam), tmp_path)
    s._proc = _Alive()
    assert s.warm(cam, 30) is False
    s._proc = None
    assert s.warm(_cam(), 30) is False
