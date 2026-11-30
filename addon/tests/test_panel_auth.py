"""The panel login: Home Assistant administrators, or the emergency key.

Run against a fake Home Assistant that speaks the three things the login
touches — `/auth/token`, `/auth/revoke` and the websocket `auth/current_user` —
so the whole round trip is exercised, not just the middleware.
"""
import os
import stat
import sys
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from petkit_local.devices.registry import DeviceRegistry
from petkit_local.web import auth as auth_mod
from petkit_local.web.auth import EMERGENCY_KEY_FILE, SESSION_COOKIE, PanelAuth, _safe_next
from petkit_local.web.hub import EventHub
from petkit_local.web.panel import create_panel_app

USERS = {"code-admin": {"id": "u1", "name": "Thijs", "is_admin": True},
         "code-user": {"id": "u2", "name": "Guest", "is_admin": False}}


def _fake_ha(revoked):
    """Just enough of Home Assistant's auth API for a login."""
    async def token(request):
        form = await request.post()
        user = USERS.get(form.get("code"))
        if form.get("grant_type") != "authorization_code" or user is None:
            return web.json_response({"error": "invalid_request"}, status=400)
        return web.json_response({"access_token": "access-" + user["id"],
                                  "refresh_token": "refresh-" + user["id"],
                                  "token_type": "Bearer", "expires_in": 1800})

    async def revoke(request):
        revoked.append((await request.post()).get("token"))
        return web.Response()

    async def websocket(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"type": "auth_required"})
        msg = await ws.receive_json()
        user = next((u for u in USERS.values()
                     if msg.get("access_token") == "access-" + u["id"]), None)
        if user is None:
            await ws.send_json({"type": "auth_invalid"})
            return ws
        await ws.send_json({"type": "auth_ok"})
        async for m in ws:
            if m.type == WSMsgType.TEXT and m.json().get("type") == "auth/current_user":
                await ws.send_json({"id": m.json()["id"], "type": "result",
                                    "success": True, "result": user})
        return ws

    app = web.Application()
    app.router.add_post("/auth/token", token)
    app.router.add_post("/auth/revoke", revoke)
    app.router.add_get("/api/websocket", websocket)
    return app


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    async def no_sleep(_):
        return None
    monkeypatch.setattr(auth_mod.asyncio, "sleep", no_sleep)

    revoked = []
    ha = TestServer(_fake_ha(revoked))
    await ha.start_server()

    panel = create_panel_app(DeviceRegistry(), None, EventHub(),
                             {"api_url": "http://x/6/", "data_dir": str(tmp_path)})
    auth = PanelAuth(str(ha.make_url("")).rstrip("/"), str(tmp_path))
    auth.install(panel)
    panel["panel_auth"] = auth
    client = TestClient(TestServer(panel))
    await client.start_server()
    try:
        yield client, auth, revoked, tmp_path
    finally:
        await client.close()
        await ha.close()


async def _login(client, code):
    """Walk the HA round trip as a browser would; returns the callback response."""
    start = await client.get("/auth/start", params={"next": "/"}, allow_redirects=False)
    assert start.status == 302
    to_ha = urlsplit(start.headers["Location"])
    query = parse_qs(to_ha.query)
    assert to_ha.path == "/auth/authorize"
    # HA requires the redirect target to live on the client_id's host and port.
    assert query["redirect_uri"][0] == query["client_id"][0] + "auth/callback"
    return await client.get("/auth/callback", allow_redirects=False,
                            params={"code": code, "state": query["state"][0]})


async def test_nothing_is_reachable_before_logging_in(setup):
    client, *_ = setup
    assert (await client.get("/api/devices")).status == 401
    page = await client.get("/", allow_redirects=False)
    assert page.status == 302
    assert page.headers["Location"].startswith("/auth/login?next=")
    assert (await client.get("/static/styles.css", allow_redirects=False)).status == 302
    # The login page itself is public, and says what it wants.
    login = await client.get("/auth/login")
    assert login.status == 200
    assert "Log in with Home Assistant" in await login.text()


async def test_an_ha_admin_gets_in_and_its_ha_token_is_revoked(setup):
    client, _, revoked, _ = setup
    done = await _login(client, "code-admin")
    assert done.status == 302 and done.headers["Location"] == "/"
    assert (await client.get("/api/devices")).status == 200
    # We wanted an identity, not standing access to Home Assistant.
    assert revoked == ["refresh-u1"]
    # And the panel offers a way out.
    assert "auth/logout" in await (await client.get("/")).text()


async def test_an_ha_user_who_is_not_an_admin_is_refused(setup):
    client, _, revoked, _ = setup
    refused = await _login(client, "code-user")
    assert refused.status == 403
    assert "not a Home Assistant administrator" in await refused.text()
    assert (await client.get("/api/devices")).status == 401
    assert revoked == ["refresh-u2"]


async def test_a_callback_this_browser_did_not_start_is_refused(setup):
    client, auth, *_ = setup
    # A state nobody issued...
    bad = await client.get("/auth/callback", params={"code": "code-admin", "state": "made-up"})
    assert bad.status == 403
    # ...and a real one, replayed from a browser without the matching cookie.
    start = await client.get("/auth/start", allow_redirects=False)
    state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]
    client.session.cookie_jar.clear()
    stolen = await client.get("/auth/callback", params={"code": "code-admin", "state": state})
    assert stolen.status == 403
    assert (await client.get("/api/devices")).status == 401


async def test_a_wrong_code_shows_an_error_not_a_crash(setup):
    client, *_ = setup
    failed = await _login(client, "code-nobody")
    assert failed.status == 403
    assert "refused the login" in await failed.text()


async def test_ha_being_down_shows_an_error_and_the_key_still_works(tmp_path, monkeypatch):
    async def no_sleep(_):
        return None
    monkeypatch.setattr(auth_mod.asyncio, "sleep", no_sleep)
    panel = create_panel_app(DeviceRegistry(), None, EventHub(), {"data_dir": str(tmp_path)})
    auth = PanelAuth("http://127.0.0.1:9", str(tmp_path))  # nothing listens there
    auth.install(panel)
    client = TestClient(TestServer(panel))
    await client.start_server()
    try:
        down = await _login(client, "code-admin")
        assert down.status == 403
        assert "Could not reach Home Assistant" in await down.text()

        key = (tmp_path / EMERGENCY_KEY_FILE).read_text().strip()
        ok = await client.post("/auth/emergency", data={"key": key, "next": "/"},
                               allow_redirects=False)
        assert ok.status == 302
        assert (await client.get("/api/devices")).status == 200
    finally:
        await client.close()


async def test_the_emergency_key_lives_only_in_the_data_folder(setup):
    client, auth, _, tmp_path = setup
    path = tmp_path / EMERGENCY_KEY_FILE
    key = path.read_text().strip()
    assert len(key) >= 40
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    # Never on the login page.
    assert key not in await (await client.get("/auth/login")).text()

    wrong = await client.post("/auth/emergency", data={"key": key + "x"}, allow_redirects=False)
    assert wrong.status == 403
    assert (await client.get("/api/devices")).status == 401

    # Kept across restarts: a second PanelAuth on the same folder reads it back.
    assert PanelAuth("http://ha", str(tmp_path)).ensure_emergency_key() == str(path)
    assert path.read_text().strip() == key


async def test_a_cross_origin_write_is_refused_even_when_logged_in(setup):
    client, *_ = setup
    await _login(client, "code-admin")
    own = f"http://{client.host}:{client.port}"
    hostile = await client.post("/api/pets", json={"name": "x"},
                                headers={"Origin": "http://192.168.1.228:9001"})
    assert hostile.status == 403
    same = await client.post("/api/pets", json={"name": "x"}, headers={"Origin": own})
    assert same.status != 403


async def test_logout_and_expiry_end_the_session(setup):
    client, auth, *_ = setup
    await _login(client, "code-admin")
    assert (await client.get("/api/devices")).status == 200
    await client.get("/auth/logout", allow_redirects=False)
    assert (await client.get("/api/devices")).status == 401

    now = [1000.0]
    auth._clock = lambda: now[0]
    await _login(client, "code-admin")
    assert (await client.get("/api/devices")).status == 200
    now[0] += auth_mod.SESSION_TTL + 1
    assert (await client.get("/api/devices")).status == 401


def test_after_login_the_browser_only_ever_goes_somewhere_on_the_panel():
    assert _safe_next("/timeline?x=1") == "/timeline?x=1"
    for hostile in ("//evil.example", "/\\evil.example", "https://evil.example", "", None):
        assert _safe_next(hostile) == "/"


async def test_without_a_ha_url_the_panel_is_unchanged(tmp_path):
    panel = create_panel_app(DeviceRegistry(), None, EventHub(), {"data_dir": str(tmp_path)})
    client = TestClient(TestServer(panel))
    await client.start_server()
    try:
        assert (await client.get("/api/devices")).status == 200
        assert "auth/logout" not in await (await client.get("/")).text()
        assert not (tmp_path / EMERGENCY_KEY_FILE).exists()
    finally:
        await client.close()


def test_the_session_cookie_is_not_readable_by_scripts():
    auth = PanelAuth("http://ha", ".")
    req = type("R", (), {"secure": False})()
    morsel = auth._logged_in(req, "x", "/").cookies[SESSION_COOKIE]  # type: ignore[arg-type]
    assert morsel["httponly"] and morsel["samesite"] == "Lax"
