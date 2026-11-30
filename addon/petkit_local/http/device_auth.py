"""Checking the `X-Device` signature on device requests — observing, for now.

Port 80 answers anyone: `dev_signup`, `dev_device_info`, the `iot_device_info`
family and `dev_oss_sts_info_new` hand out a device's signing secret, its MQTT
secret and the bucket AES key to whoever asks with the right id. The firmware
already signs every request it makes (`X-Device: id=…&nonce=…&timestamp=…&
type=…&sign=…`, an MD5 over those fields and the signing secret — see
`http/cloud_fetch.py::signature`), and the secret is one WE handed the device,
so we can check it.

What we cannot do is start refusing on a guess. A device locked out of those
endpoints loses its local cloud, and which requests the firmware actually
signs — the first `dev_signup` before it has any secret? a box still holding a
secret from PetKit's cloud? — is exactly what nobody has measured. So this
module only RECORDS a verdict per endpoint (`SignatureLedger`), logs each new
endpoint/verdict combination once, and serves the tally to the panel at
`/api/device-signatures`. Enforcement comes after a real device has been
watched through a restart, and will be decided per endpoint from that data.

Verdicts:

* `valid` — signed, and the signature matches the secret we hold for it.
* `invalid` — signed, and it does not. Either an attacker, or a device
  signing with a secret we do not have (e.g. one from PetKit's cloud).
* `unsigned` — no `X-Device` header, or one without a `sign`.
* `unknown-device` — signed, by an id no registered device has.

The clock skew of the header's `timestamp` is recorded too, because a replay
window for enforcement has to be sized from what devices actually send.
"""
from __future__ import annotations

import hmac
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from petkit_local.http.cloud_fetch import signature
from petkit_local.utils.coerce import to_int

log = logging.getLogger(__name__)

VALID = "valid"
INVALID = "invalid"
UNSIGNED = "unsigned"
UNKNOWN_DEVICE = "unknown-device"

#: app key holding the `SignatureLedger`.
LEDGER_KEY = "signature_ledger"
#: request key holding this request's verdict.
VERDICT_KEY = "x_device_verdict"

_SIGNED_FIELDS = ("id", "nonce", "timestamp", "type", "sign")
#: Bounds the ledger: one row per endpoint/verdict pair, and endpoints come
#: from the URL, which anyone can make up.
_MAX_ROWS = 200


def verdict(info: dict[str, Any] | None, device: Any) -> str:
    """Judge one request's parsed `X-Device` header against `device`.

    Hashed over the header's OWN `id` and `type` strings: the firmware signs
    what it sends, and `T5` and `t5` are different signatures. Compared
    without regard to case, as the MQTT signature has to be.
    """
    if not info or not info.get("sign") or any(not info.get(f) for f in _SIGNED_FIELDS):
        return UNSIGNED
    if device is None:
        return UNKNOWN_DEVICE
    timestamp = to_int(info.get("timestamp"), None)
    secret = getattr(device, "signing_secret", "") or ""
    if timestamp is None or not secret:
        return INVALID
    expected = signature(info["id"], info["nonce"], timestamp, info["type"], secret)
    return VALID if hmac.compare_digest(expected.lower(), str(info["sign"]).lower()) else INVALID


def endpoint_of(path: str) -> str:
    """The name to tally a request under: its last path segment."""
    return path.rstrip("/").rsplit("/", 1)[-1] or "/"


@dataclass
class _Row:
    count: int = 0
    first_ts: float = 0.0
    last_ts: float = 0.0
    max_skew: int = 0
    device_ids: set[int] = field(default_factory=set)


class SignatureLedger:
    """How each endpoint has been signed so far, since this process started."""

    def __init__(self, clock: Any = time.time) -> None:
        self._rows: dict[tuple[str, str], _Row] = {}
        self._clock = clock

    def note(self, endpoint: str, result: str, info: dict[str, Any] | None,
             device_id: int | None) -> bool:
        """Record one request. True when this endpoint/verdict pair is new."""
        key = (endpoint, result)
        row = self._rows.get(key)
        new = row is None
        if new:
            if len(self._rows) >= _MAX_ROWS:
                return False
            row = self._rows[key] = _Row(first_ts=self._clock())
        now = self._clock()
        row.count += 1
        row.last_ts = now
        ts = to_int((info or {}).get("timestamp"), None)
        if ts is not None:
            row.max_skew = max(row.max_skew, abs(int(now) - ts))
        if device_id is not None and len(row.device_ids) < 20:
            row.device_ids.add(device_id)
        return new

    def snapshot(self) -> list[dict[str, Any]]:
        """Every row, busiest endpoint first, as the panel serves it."""
        return sorted(({"endpoint": e, "verdict": v, "count": r.count,
                        "first_ts": r.first_ts, "last_ts": r.last_ts,
                        "max_skew_s": r.max_skew, "device_ids": sorted(r.device_ids)}
                       for (e, v), r in self._rows.items()),
                      key=lambda r: (r["endpoint"], -r["count"]))


def observe(request: Any, info: dict[str, Any] | None, device: Any) -> str:
    """Judge and record one device request. Never refuses anything.

    Called by `http/middleware/device.py` for every request on the device
    port; the verdict is left on the request for `withhold_secrets`. A valid
    signature also marks the device as one that signs (`Device.signs_requests`),
    persisted with the registry.
    """
    result = verdict(info, device)
    request[VERDICT_KEY] = result
    if result == VALID and device is not None and not getattr(device, "signs_requests", True):
        device.signs_requests = True
        registry = request.app.get("registry")
        if registry is not None:
            registry.mark_dirty()
        log.info("Device %s signs its requests; its secrets now go only to signed "
                 "requests in its name", getattr(device, "petkit_id", "?"))
    ledger = request.app.get(LEDGER_KEY)
    if ledger is not None:
        device_id = getattr(device, "petkit_id", None)
        if ledger.note(endpoint_of(request.path), result, info, device_id):
            log.info("Device signature: %s from %s -> %s",
                     endpoint_of(request.path),
                     device_id if device_id is not None else (info or {}).get("id", "?"),
                     result)
    return result


# --- withholding ---------------------------------------------------------------

#: Payload keys that carry a credential. Removed outright rather than blanked:
#: the firmware's parsers look each key up individually and skip an absent one
#: (see the K3 note in AGENTS.md), and the real device never receives this
#: version anyway, because it signs.
SECRET_KEYS = frozenset({"secret", "deviceSecret", "primaryAesKeyStr", "standbyAesKeyStr"})


def withhold_secrets(request: Any, device: Any) -> bool:
    """Whether this request must get its answer without credentials.

    True only for a device known to sign (`Device.signs_requests`) when this
    request is not validly signed, which makes it somebody else. A device that
    has never signed keeps today's behaviour: some models (ESP32 feeders) send
    no `X-Device` at all, and they must not lose their local cloud.
    """
    if device is None or not getattr(device, "signs_requests", False):
        return False
    if request.get(VERDICT_KEY) == VALID:
        return False
    log.warning("Withheld secrets from a %s %s request for device %s from %s; "
                "the device itself signs this request",
                request.get(VERDICT_KEY, "?"), endpoint_of(request.path),
                getattr(device, "petkit_id", "?"), request.remote)
    return True


def strip_secrets(value: Any) -> Any:
    """A copy of a payload with every `SECRET_KEYS` entry removed, at any depth."""
    if isinstance(value, dict):
        return {k: strip_secrets(v) for k, v in value.items() if k not in SECRET_KEYS}
    if isinstance(value, list):
        return [strip_secrets(v) for v in value]
    return value
