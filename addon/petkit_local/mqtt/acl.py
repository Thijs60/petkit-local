"""Who may use which topics on the device-facing broker (`--mqtt-acl`).

Without this, the broker's only check is `mqtt/auth.py`, and that check is
about IDENTITY, not reach: once connected, any client may subscribe to `#`
and read every device's telemetry, or publish a `thing/service/*` command to
any device. Worse, a client whose id has no Aliyun shape is waved through as
"internal" even under `mqtt_strict_auth`, because that is how our own bridge is
told apart from a device — so anybody on the LAN could connect as, say,
`laptop` and drive a litter box.

Two rules close that, and both are about where a client is and who it is, so
no address list ever needs maintaining:

* **"Internal" means inside this process's own host.** A non-device client id
  is accepted only from a loopback address. Our bridge connects to
  `127.0.0.1` (`main/lifecycle.py`); nothing else that is not a device has any
  business on this broker. Enforced at CONNECT, in `AliyunAuthPlugin`.
* **A device may only touch its own topics.** Every topic a PetKit device uses
  carries its product key and device name as two adjacent levels —
  `/sys/{pk}/{dn}/…`, `/{pk}/{dn}/user/get`, `/ota/device/inform/{pk}/{dn}` —
  so a subscribe, publish or delivery is allowed only when the topic names the
  client's own pair, with no wildcard before it (`/sys/+/+/#` names everyone).
  Enforced here, as an amqtt topic plugin, which the broker asks about every
  SUBSCRIBE, every PUBLISH and every delivery — including the subscriptions
  `_server_subscribe` makes on a device's behalf, which are exactly its own.

This only protects anything together with `mqtt_strict_auth`. Without strict
auth a client can still CLAIM to be a device and be let in, and then these
rules hand it that device's topics. And strict auth is only as good as the
secrets: today port 80 gives a device's MQTT secret to anyone who asks for it,
which is the next thing to close.

Off by default: a topic shape nobody has seen yet would be refused, and a
device that cannot reach its topics looks exactly like one that is ignoring
us. Every refusal is logged at WARNING with the client and topic, so such a
shape is visible the first time it happens.
"""
from __future__ import annotations

import ipaddress
import logging
from typing import TYPE_CHECKING, Any

from amqtt.plugins.base import BaseTopicPlugin

from petkit_local.mqtt.auth import parse_client_id

if TYPE_CHECKING:
    from amqtt.session import Session

log = logging.getLogger(__name__)

_WILDCARDS = ("+", "#")


def is_loopback(address: str | None) -> bool:
    """Whether `address` is this host: 127.0.0.0/8, ::1, or ::ffff:127.x."""
    if not address:
        return False
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return address == "localhost"
    mapped = getattr(ip, "ipv4_mapped", None)
    return (mapped or ip).is_loopback


def device_may_use(topic: str, pk: str, dn: str) -> bool:
    """Whether a topic (or subscription filter) belongs to device `pk`/`dn`.

    True when the levels `pk`, `dn` appear next to each other and no level up
    to and including them is a wildcard. Wildcards AFTER the identity are fine:
    `/sys/{pk}/{dn}/thing/service/#` is one device's own command space.
    """
    if not pk or not dn:
        return False
    levels = topic.split("/")
    for i in range(len(levels) - 1):
        if any(w in level for level in levels[:i + 2] for w in _WILDCARDS):
            return False
        if levels[i] == pk and levels[i + 1] == dn:
            return True
    return False


class DeviceTopicACLPlugin(BaseTopicPlugin):
    """amqtt topic plugin: loopback clients anywhere, devices on their own topics.

    Listed in the broker's `plugins` only when `mqtt_acl` is on — its mere
    presence is what turns topic filtering on in amqtt — so it carries no
    setting of its own.
    """

    def __init__(self, context: Any) -> None:
        super().__init__(context)

    async def topic_filtering(self, *, session: Session | None = None,
                              topic: str | None = None, action: Any = None) -> bool:
        """amqtt's hook: True to allow, False to refuse."""
        if session is None or topic is None:
            return False
        client_id = session.client_id or ""
        parsed = parse_client_id(client_id)
        if parsed is None:
            # Our bridge. A non-device client from anywhere else never got
            # past CONNECT (AliyunAuthPlugin), but say no here too rather than
            # trust that ordering forever.
            if is_loopback(getattr(session, "remote_address", None)):
                return True
            allowed = False
        else:
            allowed = device_may_use(topic, parsed["product_key"], parsed["device_name"])
        if not allowed:
            log.warning("MQTT ACL: refused %s on %r for client %r from %s",
                        getattr(action, "value", action), topic, client_id,
                        getattr(session, "remote_address", "?"))
        return allowed
