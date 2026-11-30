"""The device-facing TLS listener must accept the ciphers a device offers.

The device's mbedtls offers only RSA key-exchange and PSK suites, so the
broker's SSL context is widened past Python's defaults (`mqtt/broker.py::
_accept_device_ciphers`). That hook broke silently when amqtt 0.12 turned
`_create_ssl_context` from a staticmethod into a method: every freshly built
image died at startup, and no test noticed because nothing built a context.
"""
import ssl

from amqtt.broker import Broker, BrokerConfig
from amqtt.contexts import ListenerConfig

from petkit_local.mqtt.broker import _accept_device_ciphers, ensure_self_signed


def _tls_broker(tmp_path):
    cert, key = str(tmp_path / "broker.crt"), str(tmp_path / "broker.key")
    assert ensure_self_signed(cert, key)
    listener = ListenerConfig(type="tcp", bind="127.0.0.1:0", ssl=True,
                              certfile=cert, keyfile=key)
    broker = Broker(BrokerConfig(listeners={"default": listener}))
    return broker, listener


async def test_the_widened_context_is_built_the_way_amqtt_calls_it(tmp_path):
    broker, listener = _tls_broker(tmp_path)
    _accept_device_ciphers(broker)

    # Exactly the call amqtt's `_start_listeners` makes.
    ctx = broker._create_ssl_context(listener)

    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    names = {c["name"] for c in ctx.get_ciphers()}
    # A plain-RSA key-exchange suite: what the device offers, and what
    # Python's default context leaves out.
    assert any(n.startswith("AES") and "ECDHE" not in n and "DHE" not in n for n in names)


async def test_a_tls_broker_actually_starts(tmp_path):
    broker, _ = _tls_broker(tmp_path)
    _accept_device_ciphers(broker)
    await broker.start()
    await broker.shutdown()
