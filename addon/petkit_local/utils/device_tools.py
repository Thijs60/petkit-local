"""Small helper programs the add-on hands a device to run.

Unlike a patcher's files, these are not installed: a device fetches one into
its own RAM (`/tmp`) the first time it needs it after a boot, from a fixed URL
on the same host as its API, and runs it there. So the list is a whitelist of
plain files in `web/static/bin` (sources and build scripts beside them), and
the route serving them (`http/server.py::handle_device_tool`) answers nothing
else.
"""
from __future__ import annotations

import os
from urllib.parse import urlparse

BIN_DIR = os.path.join(os.path.dirname(__file__), "..", "web", "static", "bin")

#: `pkptz.c`: sends the camera-pan message the PetKit app's live view would,
#: straight to `ctrl` (`ha/ptz.py`). MIPS32r2 little-endian, static.
PKPTZ = "pkptz-mipsel"

DEVICE_TOOLS = frozenset({PKPTZ})

#: Where the route lives, under the device API's host and port.
TOOLS_PATH = "/tools"


def tool_path(name: str) -> str | None:
    """The local file for a whitelisted tool, or None for anything else."""
    if name not in DEVICE_TOOLS:
        return None
    path = os.path.join(BIN_DIR, name)
    return path if os.path.isfile(path) else None


def tool_url(api_url: str, name: str) -> str | None:
    """Where a device downloads `name`: the host and port it already reaches
    for its API (`api_url`), never a guess. None when that is not configured."""
    parsed = urlparse(api_url or "")
    if not parsed.hostname or name not in DEVICE_TOOLS:
        return None
    return f"http://{parsed.hostname}:{parsed.port or 80}{TOOLS_PATH}/{name}"
