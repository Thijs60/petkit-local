"""Panel login: Home Assistant administrators, or the emergency key on the NAS.

Off unless `panel_auth_ha_url` is set. As a Home Assistant add-on the panel is
reached through Ingress, which already puts HA's own login in front of it, so
this exists for the other installs — a plain container (TrueNAS, Docker) where
port 8099 otherwise answers anyone on the network.

**Log in with Home Assistant.** HA is its own OAuth2 provider for apps that
identify themselves by URL (IndieAuth-style client ids — the mechanism its
companion apps use). The browser is sent to `{ha}/auth/authorize` with our
panel URL as `client_id`, HA's login page does the authentication (including
any 2FA the user set up), and HA redirects back with a one-time code. We trade
the code for tokens at `{ha}/auth/token`, ask HA over its websocket API who
that is (`auth/current_user`), and admit only `is_admin`. The HA refresh token
is revoked straight away: we wanted an identity, not standing access to HA,
and leaving it would add an entry to the user's HA profile on every login.
HA requires the `redirect_uri` to share the `client_id`'s host and port, which
it does: both are this panel, as the browser addressed it.

**The emergency key** is for when HA is down. It is generated once into
`{data_dir}/panel_emergency_key` and never logged or shown anywhere, so only
somebody who can read the add-on's data folder — on TrueNAS, an admin of the
NAS — can use it. Delete the file and restart to rotate it.

**Sessions** live in memory: a restart logs everybody out, which costs one
login and means there is no session file to steal. A session is fixed-length
(`SESSION_TTL`), so an admin removed in HA loses access within that window.

**Cross-site requests.** The cookie is `SameSite=Lax`, so another website
cannot ride it on a POST. That rule is per SITE, and every port of this NAS
is the same site — so unsafe methods and websocket upgrades must also carry an
`Origin` matching the panel itself when the browser sends one.
"""
from __future__ import annotations

import asyncio
import hmac
import html
import logging
import os
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlencode, urlsplit

import aiohttp
from aiohttp import web

from petkit_local.utils.crypto import load_or_create_secret

log = logging.getLogger(__name__)

SESSION_COOKIE = "petkit_panel_session"
STATE_COOKIE = "petkit_panel_login"
#: How long one login lasts. Also the longest an admin demoted in HA keeps
#: access, since the role is checked at login, not on every request.
SESSION_TTL = 12 * 3600
#: How long the round trip through HA's login page may take.
LOGIN_TTL = 10 * 60
EMERGENCY_KEY_FILE = "panel_emergency_key"
#: Everything under here is reachable without a session — the login itself.
AUTH_PREFIX = "/auth/"
_UNSAFE = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_HA_TIMEOUT = aiohttp.ClientTimeout(total=15)
#: Bounds an in-memory table a stream of unauthenticated requests can grow.
_MAX_PENDING = 256


class LoginError(Exception):
    """A login that HA did not complete; the message is shown to the user."""




def _safe_next(target: str | None) -> str:
    """Where to go after logging in: a path on THIS panel, never elsewhere.

    `//evil.example` and `/\\evil.example` are protocol-relative URLs a
    browser follows off-site, so only a single leading slash is accepted.
    """
    if not target or not target.startswith("/") or target.startswith(("//", "/\\")):
        return "/"
    return target


def _redirect(location: str) -> web.Response:
    """A plain 302. Returned rather than raised so cookies can be set on it —
    aiohttp deprecates RETURNING its HTTPFound exception."""
    return web.Response(status=302, headers={"Location": location})


def _origin_of(request: web.Request) -> str:
    """This panel's own origin, as the browser addressed it."""
    return f"{request.scheme}://{request.host}"


class PanelAuth:
    """Sessions, the login routes, and the middleware that enforces both."""

    def __init__(self, ha_url: str, data_dir: str, *, require_admin: bool = True,
                 clock: Callable[[], float] = time.time) -> None:
        """
        Args:
            ha_url: Home Assistant's base URL as BOTH the browser and this
                process can reach it, e.g. `http://192.168.1.90:8123`.
            data_dir: Where the emergency key file lives.
            require_admin: Admit only HA administrators (the default and the
                point); False admits any HA user.
        """
        self.ha_url = ha_url.rstrip("/")
        self.require_admin = require_admin
        self.key_path = os.path.join(data_dir, EMERGENCY_KEY_FILE)
        self._clock = clock
        #: session id -> (expires, who)
        self._sessions: dict[str, tuple[float, str]] = {}
        #: login state -> (expires, where to go afterwards)
        self._pending: dict[str, tuple[float, str]] = {}
        self._emergency_key = ""

    def ensure_emergency_key(self) -> str:
        """Create the emergency key file if needed. Returns its PATH, never the key."""
        self._emergency_key = load_or_create_secret(self.key_path)
        return self.key_path

    # --- wiring ---------------------------------------------------------------

    def install(self, app: web.Application) -> None:
        """Add the middleware and the `/auth/*` routes to the panel app."""
        self.ensure_emergency_key()
        app.middlewares.append(self.middleware)
        app.router.add_get("/auth/login", self.handle_login_page)
        app.router.add_get("/auth/start", self.handle_start)
        app.router.add_get("/auth/callback", self.handle_callback)
        app.router.add_post("/auth/emergency", self.handle_emergency)
        app.router.add_get("/auth/logout", self.handle_logout)

    @web.middleware
    async def middleware(self, request: web.Request,
                         handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
                         ) -> web.StreamResponse:
        """Let a logged-in, same-origin request through; send the rest to log in."""
        if not self._same_origin(request):
            return web.json_response({"error": "cross-origin request refused"}, status=403)
        if request.path.startswith(AUTH_PREFIX):
            return await handler(request)
        if self.session_user(request) is not None:
            return await handler(request)
        if request.path.startswith("/api/"):
            return web.json_response({"error": "login required"}, status=401)
        raise web.HTTPFound("/auth/login?" + urlencode({"next": request.path_qs}))

    def _same_origin(self, request: web.Request) -> bool:
        """False only for a browser request that names a DIFFERENT origin.

        Checked on state-changing methods and websocket upgrades. A request
        without `Origin` (curl, a script) carries no browser cookie it did not
        put there itself, so it is judged by its session like any other.
        """
        is_upgrade = request.headers.get("Upgrade", "").lower() == "websocket"
        if request.method not in _UNSAFE and not is_upgrade:
            return True
        origin = request.headers.get("Origin")
        return origin is None or origin == _origin_of(request)

    # --- sessions -------------------------------------------------------------

    def new_session(self, who: str) -> str:
        """Start a session for `who` and return its id."""
        self._expire()
        sid = secrets.token_urlsafe(32)
        self._sessions[sid] = (self._clock() + SESSION_TTL, who)
        return sid

    def session_user(self, request: web.Request) -> str | None:
        """Who this request is logged in as, or None."""
        sid = request.cookies.get(SESSION_COOKIE)
        entry = self._sessions.get(sid) if sid else None
        if entry is None:
            return None
        expires, who = entry
        if expires <= self._clock():
            self._sessions.pop(sid, None)
            return None
        return who

    def _expire(self) -> None:
        now = self._clock()
        for table in (self._sessions, self._pending):
            for key in [k for k, (exp, _) in table.items() if exp <= now]:
                del table[key]

    def _logged_in(self, request: web.Request, who: str, target: str) -> web.Response:
        response = _redirect(_safe_next(target))
        response.set_cookie(SESSION_COOKIE, self.new_session(who), max_age=SESSION_TTL,
                            httponly=True, samesite="Lax", secure=request.secure, path="/")
        response.del_cookie(STATE_COOKIE, path="/")
        log.info("Panel login: %s", who)
        return response

    # --- routes ---------------------------------------------------------------

    async def handle_login_page(self, request: web.Request,
                                message: str = "") -> web.Response:
        """The login page: one button to HA, one field for the emergency key."""
        target = _safe_next(request.query.get("next"))
        start = "/auth/start?" + urlencode({"next": target})
        who = "an administrator" if self.require_admin else "a user"
        notice = f'<p class="err">{html.escape(message)}</p>' if message else ""
        body = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>PetKit Local — log in</title>
<style>
:root{{color-scheme:light dark;--fg:#1f2328;--bg:#f6f7f9;--card:#fff;--mut:#6b7280;--line:#e3e6ea;--acc:#03a9f4}}
@media (prefers-color-scheme:dark){{:root{{--fg:#e6e8eb;--bg:#111418;--card:#1a1e24;--mut:#9aa4b2;--line:#2a2f36}}}}
body{{margin:0;font:15px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--fg);display:grid;place-items:center;min-height:100vh;padding:16px;box-sizing:border-box}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:24px;max-width:380px;width:100%}}
h1{{font-size:20px;margin:0 0 4px}} p{{margin:8px 0}} .mut{{color:var(--mut);font-size:13px}} .err{{color:#d32f2f}}
a.btn,button{{display:block;width:100%;box-sizing:border-box;text-align:center;padding:10px;border-radius:8px;border:0;background:var(--acc);color:#fff;font:inherit;text-decoration:none;cursor:pointer}}
details{{margin-top:20px}} input{{width:100%;box-sizing:border-box;padding:9px;border-radius:8px;border:1px solid var(--line);background:transparent;color:inherit;font:inherit;margin:8px 0}}
</style></head><body><main class="card">
<h1>🐾 PetKit Local</h1>
<p class="mut">The admin panel needs {who} of Home Assistant.</p>
{notice}
<p><a class="btn" href="{html.escape(start)}">Log in with Home Assistant</a></p>
<details><summary class="mut">Home Assistant is down?</summary>
<form method="post" action="/auth/emergency">
<input type="hidden" name="next" value="{html.escape(target)}">
<input type="password" name="key" autocomplete="off" placeholder="Emergency key" aria-label="Emergency key" required>
<button type="submit">Log in with the emergency key</button>
</form>
<p class="mut">The key is in the file <code>{EMERGENCY_KEY_FILE}</code> in petkit-local's data folder.</p>
</details>
</main></body></html>"""
        status = 403 if message else 200
        return web.Response(text=body, content_type="text/html", status=status)

    async def handle_start(self, request: web.Request) -> web.Response:
        """Send the browser to HA's login page."""
        self._expire()
        if len(self._pending) >= _MAX_PENDING:
            return await self.handle_login_page(request, "Too many logins in progress — try again shortly.")
        state = secrets.token_urlsafe(24)
        self._pending[state] = (self._clock() + LOGIN_TTL, _safe_next(request.query.get("next")))
        client_id, redirect_uri = self._client(request)
        query = urlencode({"response_type": "code", "client_id": client_id,
                           "redirect_uri": redirect_uri, "state": state})
        response = _redirect(f"{self.ha_url}/auth/authorize?{query}")
        # Ties the callback to THIS browser: a code someone else's login
        # produced cannot be replayed into a session here.
        response.set_cookie(STATE_COOKIE, state, max_age=LOGIN_TTL, httponly=True,
                            samesite="Lax", secure=request.secure, path="/")
        return response

    async def handle_callback(self, request: web.Request) -> web.StreamResponse:
        """HA sent the browser back: verify, look the user up, start a session."""
        state = request.query.get("state", "")
        pending = self._pending.pop(state, None)
        if (not state or pending is None or pending[0] <= self._clock()
                or not hmac.compare_digest(state, request.cookies.get(STATE_COOKIE, ""))):
            return await self.handle_login_page(request, "That login expired or did not start here. Try again.")
        code = request.query.get("code")
        if not code:
            return await self.handle_login_page(request, "Home Assistant did not log you in.")
        client_id, _ = self._client(request)
        try:
            user = await self.identify(code, client_id)
        except LoginError as e:
            return await self.handle_login_page(request, str(e))
        name = str(user.get("name") or user.get("id") or "?")
        if self.require_admin and not user.get("is_admin"):
            log.warning("Panel login refused for HA user %r: not an administrator", name)
            return await self.handle_login_page(
                request, f"{name} is not a Home Assistant administrator.")
        return self._logged_in(request, f"HA user {name}", pending[1])

    async def handle_emergency(self, request: web.Request) -> web.StreamResponse:
        """Log in with the key from the data folder."""
        form = await request.post()
        given = str(form.get("key", "")).strip()
        if not self._emergency_key or not hmac.compare_digest(
                given.encode(), self._emergency_key.encode()):
            # A pause per wrong guess costs a person nothing and a guesser a lot.
            await asyncio.sleep(1.0)
            log.warning("Panel emergency login refused from %s", request.remote)
            return await self.handle_login_page(request, "That emergency key is not right.")
        log.warning("Panel opened with the EMERGENCY KEY from %s", request.remote)
        return self._logged_in(request, "emergency key", str(form.get("next", "/")))

    async def handle_logout(self, request: web.Request) -> web.Response:
        """End this browser's session."""
        sid = request.cookies.get(SESSION_COOKIE)
        if sid:
            self._sessions.pop(sid, None)
        response = _redirect("/auth/login")
        response.del_cookie(SESSION_COOKIE, path="/")
        return response

    # --- talking to Home Assistant ---------------------------------------------

    def _client(self, request: web.Request) -> tuple[str, str]:
        """`(client_id, redirect_uri)` — this panel's URL, as the browser sees it."""
        client_id = _origin_of(request) + "/"
        return client_id, client_id + "auth/callback"

    async def identify(self, code: str, client_id: str) -> dict[str, Any]:
        """Trade a login code for the HA user it belongs to.

        Returns HA's `auth/current_user` result (`id`, `name`, `is_admin`, …).

        Raises:
            LoginError: HA refused the code, or could not be reached.
        """
        try:
            async with aiohttp.ClientSession(timeout=_HA_TIMEOUT) as http:
                async with http.post(f"{self.ha_url}/auth/token", data={
                        "grant_type": "authorization_code", "code": code,
                        "client_id": client_id}) as r:
                    if r.status != 200:
                        raise LoginError("Home Assistant refused the login. Try again.")
                    tokens = await r.json()
                access, refresh = tokens.get("access_token"), tokens.get("refresh_token")
                if not access:
                    raise LoginError("Home Assistant sent no access token.")
                try:
                    return await self._current_user(http, access)
                finally:
                    if refresh:
                        await self._revoke(http, refresh)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            log.warning("Panel login: could not complete the HA login: %s", e)
            raise LoginError("Could not reach Home Assistant to finish the login.") from e

    async def _current_user(self, http: aiohttp.ClientSession, access: str) -> dict[str, Any]:
        """Ask HA's websocket API who `access` belongs to."""
        ws_url = "ws" + self.ha_url[len("http"):] + "/api/websocket" \
            if self.ha_url.startswith("http") else self.ha_url + "/api/websocket"
        async with http.ws_connect(ws_url) as ws:
            await ws.receive_json()  # auth_required
            await ws.send_json({"type": "auth", "access_token": access})
            if (await ws.receive_json()).get("type") != "auth_ok":
                raise LoginError("Home Assistant did not accept its own token.")
            await ws.send_json({"id": 1, "type": "auth/current_user"})
            reply = await ws.receive_json()
        if not reply.get("success") or not isinstance(reply.get("result"), dict):
            raise LoginError("Home Assistant would not say who logged in.")
        return reply["result"]

    async def _revoke(self, http: aiohttp.ClientSession, refresh: str) -> None:
        """Best effort: drop the refresh token HA just issued us."""
        try:
            async with http.post(f"{self.ha_url}/auth/revoke", data={"token": refresh}) as r:
                if r.status in (404, 405):
                    # Older HA: the deprecated form of the same request.
                    async with http.post(f"{self.ha_url}/auth/token",
                                         data={"token": refresh, "action": "revoke"}):
                        pass
        except (aiohttp.ClientError, asyncio.TimeoutError):
            log.debug("Panel login: could not revoke the HA refresh token", exc_info=True)


def describe(auth: PanelAuth | None) -> str:
    """One line for the startup log saying how the panel is protected."""
    if auth is None:
        return "no login (anyone who can reach the port)"
    who = "administrators" if auth.require_admin else "users"
    host = urlsplit(auth.ha_url).netloc or auth.ha_url
    return f"Home Assistant {who} via {host}; emergency key in {auth.key_path}"
