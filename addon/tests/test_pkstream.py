"""`pkstream`, our own video server for the box, against a stand-in camera.

These run the real program: `pkstream.c` compiled for this machine, reading a
buffer that `pkstream_simbox.c` writes the way the firmware does. They need
Linux and a C compiler and are skipped without; CI has both.

To run them from Windows, compile with Zig and run in any WSL distribution:

    PKSTREAM_CC="python -m ziglang cc -target x86_64-linux-musl"
    PKSTREAM_RUN="wsl -d <distribution> -e"
    PKSTREAM_PATHS="C:/=/mnt/c/"
"""
from __future__ import annotations

import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from itertools import pairwise
from pathlib import Path

import pytest

SOURCE = Path(__file__).parent.parent / "petkit_local/web/static/bin/pkstream.c"
SIMBOX = Path(__file__).parent / "pkstream_simbox.c"
RUN = shlex.split(os.environ.get("PKSTREAM_RUN", ""))
CC = shlex.split(os.environ.get("PKSTREAM_CC", "")) or [
    c for c in [shutil.which("cc") or shutil.which("gcc")] if c]

pytestmark = pytest.mark.skipif(
    not CC or not (sys.platform == "linux" or RUN), reason="needs Linux and a C compiler")


def _there(path: Path) -> str:
    """`path` as the machine running the programs sees it."""
    text = path.as_posix()
    here, _, there = os.environ.get("PKSTREAM_PATHS", "").partition("=")
    return there + text[len(here):] if here and text.startswith(here) else text


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """Both programs, compiled once."""
    out = tmp_path_factory.mktemp("pkstream")
    marker, tserver = out / "tserver-ran", out / "tserver"
    tserver.write_text(f"#!/bin/sh\necho yes > {_there(marker)}\nsleep 1\n", newline="\n")
    tserver.chmod(0o755)
    shm, queue = f"/tmp/pkstream-test-{os.getpid()}", f'-DMEDIA_QUEUE="/pkstream-test-{os.getpid()}"'
    subprocess.run([*CC, "-O2", "-Wall", "-Wextra", f'-DSHM_PATH="{shm}"',
                    f'-DTSERVER="{_there(tserver)}"', queue,
                    "-o", str(out / "pkstream"), str(SOURCE), "-lrt"], check=True)
    subprocess.run([*CC, "-O2", queue, "-o", str(out / "simbox"), str(SIMBOX), "-lrt"], check=True)
    yield {"dir": out, "shm": shm, "marker": marker}
    subprocess.run([*RUN, "rm", "-f", shm], check=False)


class Box:
    """A stand-in camera and a pkstream serving it."""

    def __init__(self, built, mode: str, speed: int):
        self.built, self.port, self.procs = built, _free_port(), []
        if mode != "none":
            sim = self._start("simbox", built["shm"], mode, str(speed))
            assert sim.stdout.readline().strip() == b"ready"
        self.server = self._start("pkstream", "--port", str(self.port))
        self._wait_for_port()

    def _start(self, name, *args):
        # The shell reports its pid and becomes the program, so that a program
        # started through a wrapper (wsl) can still be signalled and looked at.
        cmd = [*RUN, "sh", "-c", 'echo $$; exec "$@"', "sh", _there(self.built["dir"] / name), *args]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
        proc.box_pid = int(proc.stdout.readline())
        self.procs.append(proc)
        return proc

    def _wait_for_port(self):
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), 1).close()
                return
            except OSError:
                time.sleep(0.05)
        raise AssertionError("pkstream never listened")

    def sh(self, script: str) -> str:
        return subprocess.run([*RUN, "sh", "-c", script], capture_output=True, text=True).stdout

    def memory(self) -> tuple[int, int, int]:
        """(private data kB, buffer mappings, open files) of pkstream."""
        pid = self.server.box_pid
        out = self.sh(f"grep VmData /proc/{pid}/status; grep -c pkstream-test /proc/{pid}/maps; "
                      f"ls /proc/{pid}/fd | wc -l").split()
        return int(out[1]), int(out[3]), int(out[4])

    def open(self, path="/main.flv?audio=1", timeout=15):
        return urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=timeout)

    def record(self, seconds: float, path="/main.flv?audio=1", pause: float = 0) -> list:
        with self.open(path) as r:
            assert r.headers["Content-Type"] == "video/x-flv"
            time.sleep(pause)
            data, end = b"", time.monotonic() + seconds
            while time.monotonic() < end:
                data += r.read1(65536)
        return parse_flv(data)

    def close(self):
        pids = " ".join(str(p.box_pid) for p in self.procs)
        subprocess.run([*RUN, "sh", "-c", f"kill -9 {pids}"], check=False, capture_output=True)
        for p in self.procs:
            p.wait(10)
            p.stdout.close()


@pytest.fixture
def box(built):
    made = []

    def make(mode="normal", speed=1) -> Box:
        made.append(Box(built, mode, speed))
        return made[-1]
    yield make
    for b in made:
        b.close()


def parse_flv(data: bytes) -> list[tuple[int, int, bytes]]:
    """`[(type, timestamp ms, body)]`; asserts the framing of every whole tag."""
    assert data[:4] == b"FLV\x01" and data[9:13] == b"\0\0\0\0"
    tags, p = [], 13
    while p + 11 <= len(data):
        size = int.from_bytes(data[p + 1:p + 4], "big")
        if p + 15 + size > len(data):
            break
        assert int.from_bytes(data[p + 11 + size:p + 15 + size], "big") == size + 11
        stamp = int.from_bytes(data[p + 4:p + 7], "big") | data[p + 7] << 24
        tags.append((data[p], stamp, data[p + 11:p + 11 + size]))
        p += 15 + size
    return tags


def pictures(tags) -> list[tuple[int, bool, int]]:
    """`[(frame number, key frame, ms)]`; asserts every picture arrived whole."""
    out = []
    for kind, ms, body in tags:
        if kind != 9 or body[1] != 1:
            continue
        nals, p = [], 5
        while p < len(body):
            n = int.from_bytes(body[p:p + 4], "big")
            nals.append(body[p + 4:p + 4 + n])
            p += 4 + n
        assert p == len(body)
        key = body[0] == 0x17
        assert [n[0] & 31 for n in nals] == ([7, 8, 5] if key else [1])
        num = int(nals[-1][1:9], 16)
        assert set(nals[-1][9:]) == {ord("a") + num % 26}, f"frame {num} is torn"
        out.append((num, key, ms))
    return out


def test_main_stream_has_picture_and_sound(box):
    tags = box().record(3)
    kinds = [(kind, body[0], body[1]) for kind, _, body in tags]
    # The decoder settings come first and, unchanged, only once: go2rtc reads
    # them while probing and skips them afterwards.
    assert kinds[0] == (9, 0x17, 0)
    assert kinds.count((9, 0x17, 0)) == 1 and kinds.count((8, 0xAF, 0)) == 1
    assert next(b for k, _, b in tags if k == 8) == b"\xaf\x00\x14\x08"  # AAC-LC 16 kHz mono
    shots = pictures(tags)
    assert shots[0][1] and shots[0][2] == 0
    steps = [b[2] - a[2] for a, b in pairwise(shots)]
    assert set(steps) == {40}, "a picture is missing or out of order"
    assert len(shots) > 40
    assert sum(k == 8 for k, _, _ in tags) > 10


def test_sub_stream_without_sound(box):
    tags = box().record(2, "/sub.flv")
    assert {k for k, _, _ in tags} == {9}
    main_sps, sub_sps = bytes.fromhex("80420216"), bytes.fromhex("808410e9")
    assert sub_sps in tags[0][2] and main_sps not in tags[0][2]
    assert len(pictures(tags)) > 20


def test_reconnecting_does_not_grow(box):
    """What this program exists for: the firmware's own server loses a frame
    copy and maps the 2 MB buffer again for every connection."""
    b = box(speed=100)
    for _ in range(3):
        b.record(0.05)
    time.sleep(0.2)
    before = b.memory()
    for _ in range(150):
        b.record(0.01)
    time.sleep(0.2)
    after = b.memory()
    assert after[1] == before[1] == 1
    assert after[2] == before[2]
    assert after[0] - before[0] <= 64


def test_several_viewers_at_once_and_a_fifth_refused(box):
    b = box()
    viewers = [b.open() for _ in range(4)]
    assert all(parse_flv(v.read(20000)) for v in viewers)
    with pytest.raises((urllib.error.URLError, ConnectionError, OSError)):
        b.open(timeout=5).read(1)
    for v in viewers:
        v.close()
    time.sleep(0.2)
    assert pictures(b.record(1))


def test_a_viewer_that_pauses_loses_nothing(box):
    """The box holds ~14 s; a hiccup in the Wi-Fi is caught up from there."""
    shots = pictures(box().record(3, pause=5))
    assert {b[2] - a[2] for a, b in pairwise(shots)} == {40}
    assert shots[-1][2] > 5000


def test_an_overtaken_viewer_never_gets_a_torn_picture(box):
    """A camera 400 times too fast laps the buffer several times a second.
    `pictures` asserts each one is whole; after a jump, a key frame comes first."""
    shots = pictures(box(speed=400).record(5))
    assert len(shots) > 100
    jumps = [b for a, b in pairwise(shots) if b[2] - a[2] != 40]
    assert jumps, "the viewer was never overtaken: this tested nothing"
    assert all(key for _, key, _ in jumps)


def test_survives_the_firmware_emptying_the_buffer(box):
    shots = pictures(box("reset").record(8))
    assert sum(b[0] < a[0] for a, b in pairwise(shots)) >= 2
    assert all(b[1] for a, b in pairwise(shots) if b[0] < a[0])


def test_unknown_paths_and_nonsense_are_turned_away(box):
    b = box()
    with pytest.raises(urllib.error.HTTPError) as e:
        b.open("/etc/passwd")
    assert e.value.code == 404
    for junk in (b"\0" * 2000, b"POST /main.flv HTTP/1.1\r\n\r\n", b"\r\n\r\n", b"GET"):
        with socket.create_connection(("127.0.0.1", b.port), 5) as s:
            s.sendall(junk)
    assert pictures(b.record(1))


def test_a_new_viewer_gets_a_picture_at_once(box):
    """It asks the camera for a key frame instead of waiting up to 4 s for one."""
    b = box()
    b.record(0.1)
    waits = []
    for _ in range(4):
        start = time.monotonic()
        b.open().close()
        waits.append(time.monotonic() - start)
        time.sleep(0.3)
    assert max(waits) < 1


def test_ignores_the_watchdogs_killall(box):
    b = box()
    b.sh(f"kill {b.server.box_pid}")
    assert pictures(b.record(1))


def test_a_second_copy_leaves(box, built):
    """The watchdog starts one every minute."""
    b = box()
    run = subprocess.run([*RUN, _there(built["dir"] / "pkstream"), "--port", str(b.port)],
                         timeout=10, capture_output=True)
    assert run.returncode == 1


def test_an_unknown_buffer_hands_over_to_tserver(box, built):
    built["marker"].unlink(missing_ok=True)
    b = box("garbled")
    assert b.server.wait(15) == 1
    assert built["marker"].exists()


def test_check_says_it_runs(built):
    assert subprocess.run([*RUN, _there(built["dir"] / "pkstream"), "--check"]).returncode == 0
