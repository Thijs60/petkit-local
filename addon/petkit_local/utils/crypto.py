"""Credential generation for the Aliyun IoT identity we hand each device.

The real PetKit cloud issues every device an Aliyun IoT triple (product key,
device name, device secret). We are that cloud here, so we mint the values
ourselves — they only have to have the SHAPE the firmware and our own MQTT auth
plugin expect, since both ends of the check are ours (`mqtt/auth.py` verifies a
signature computed with the very secret we handed out).

They are still generated with `secrets`, not `random`: the secret is the only
thing standing between a LAN neighbour and a device's MQTT session, and the
values are persisted to `devices.json` for the life of the device, so a
predictable one cannot be rotated away later.
"""
from __future__ import annotations

import os
import secrets
import stat

from petkit_local.utils.jsonio import atomic_write_text


def generate_device_secret() -> str:
    """A device secret: 32 lowercase hex characters.

    The value is opaque to everything that handles it — the device stores it and
    signs its MQTT connect with it, and `mqtt/auth.py` re-computes that
    signature from the same string — so only its unpredictability matters.
    """
    return secrets.token_hex(16)


def generate_product_key() -> str:
    """An Aliyun-shaped product key: the literal "a1" plus 8 hex characters.

    Aliyun product keys start with "a1", so ours does too. It ends up in the
    MQTT client id (`{pk}.{dn}|...`) and in every device topic
    (`/sys/{pk}/{dn}/...`), but is only ever compared against the copy we handed
    the device, so the value itself is arbitrary.
    """
    # token_hex(5) is 10 characters; the trailing pair is dropped to leave 8.
    return "a1" + secrets.token_hex(5)[:8]

def load_or_create_secret(path: str, nbytes: int = 32) -> str:
    """The secret stored at `path`, generating and persisting one if absent.

    Written atomically and then made owner-only, so the one place the secret
    exists is a file that only an admin of the host (or the container) reads.
    An existing secret is never replaced: the emergency key and the RTSP
    password are both things a person has copied somewhere.
    """
    try:
        with open(path, encoding="ascii") as f:
            existing = f.read().strip()
        if existing:
            return existing
    except FileNotFoundError:
        pass
    value = secrets.token_urlsafe(nbytes)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    atomic_write_text(path, value + "\n")
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass  # a filesystem without POSIX modes; the data dir is still private
    return value
