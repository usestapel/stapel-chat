"""Both chat sockets end when the token they were admitted with expires.

No claims are injected. The token is minted by core's token API and the
handshake goes through ``build_websocket_application`` over chat's own
``routing.websocket_urlpatterns`` — core's real JWT middleware, the real
router, the real consumers. The expiry check lives in stapel-realtime's base
consumer; these tests prove it reaches chat's conversation and inbox sockets,
and that a write frame arriving after ``exp`` never touches the database.

The consumers' wall clock (``time.time``) is moved with ``monkeypatch``; the
handshake's clock is PyJWT's and is never faked, so the reconnect test waits
for a two-second token to really expire.
"""
import asyncio
import json
import time

import pytest
from asgiref.sync import sync_to_async
from channels.db import database_sync_to_async
from channels.testing.websocket import WebsocketCommunicator
from stapel_realtime import consumers as realtime_consumers
from stapel_realtime import envelope as wire
from stapel_realtime.asgi import build_websocket_application
from stapel_realtime.close_codes import CLOSE_UNAUTHENTICATED
from stapel_realtime.testing import StreamClient

from stapel_chat import services
from stapel_chat.routing import websocket_urlpatterns

from .test_realtime import _subscribed

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db(transaction=True)]

#: One heartbeat tick is HEARTBEAT_S + the (at least one second) pong window.
TICKS = 2.5


@pytest.fixture
def provider(settings):
    from stapel_core.django.jwt.provider import jwt_provider

    settings.JWT_ACCESS_TOKEN_LIFETIME = 3600
    jwt_provider.reset()
    yield jwt_provider
    jwt_provider.reset()


@pytest.fixture
def beating(settings):
    settings.STAPEL_REALTIME = {
        "HEARTBEAT_S": 0.05,
        "HEARTBEAT_TIMEOUT_S": 1,
        "ALLOWED_ORIGINS": [],
    }


@pytest.fixture
def clock(monkeypatch):
    """The consumers' wall clock; ``clock.at(t)`` pins it to ``t``."""
    real = time.time

    class Clock:
        pinned = None

        def at(self, t):
            self.pinned = float(t)

    c = Clock()
    monkeypatch.setattr(
        realtime_consumers.time,
        "time",
        lambda: real() if c.pinned is None else c.pinned,
    )
    return c


def _setup():
    from django.contrib.auth import get_user_model

    User = get_user_model()
    a = User.objects.create_user(username="ta", email="ta@x.com", password="x")
    b = User.objects.create_user(username="tb", email="tb@x.com", password="x")
    return a, b, services.create_direct(owner=a, other_user_id=b.id)


async def _mint(provider, user):
    access, _refresh = await sync_to_async(provider.create_tokens)(user)
    exp = provider.handler.decode_token(access, verify=False)["exp"]
    return access, int(exp)


async def _connect(token, path):
    app = build_websocket_application(websocket_urlpatterns, allowed_origins=[])
    comm = WebsocketCommunicator(
        app, path, headers=[(b"authorization", f"Bearer {token}".encode())]
    )
    connected, detail = await comm.connect()
    return StreamClient(
        comm, connected=connected, close_code=None if connected else detail
    )


def _frame(message):
    return wire.parse_frame(json.loads(message["text"]))


async def _until_closed(sock, timeout):
    """Answer pings like a live client; return (close code, frames seen)."""
    frames = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        left = deadline - loop.time()
        assert left > 0, f"socket still open after {timeout}s; saw {frames}"
        message = await sock.communicator.receive_output(timeout=left)
        if message["type"] == "websocket.close":
            return message.get("code"), frames
        frame = _frame(message)
        if frame.type == wire.PING:
            await sock.send(wire.PONG)
            continue
        frames.append(frame)


async def _alive_for(sock, seconds):
    """Pong through ``seconds`` of heartbeat; fail if the server closes."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    pings = 0
    while (left := deadline - loop.time()) > 0:
        if await sock.communicator.receive_nothing(timeout=min(left, 0.1)):
            continue
        message = await sock.communicator.receive_output(timeout=1)
        assert message["type"] != "websocket.close", (
            f"closed {message.get('code')} while the token was valid"
        )
        if _frame(message).type == wire.PING:
            pings += 1
            await sock.send(wire.PONG)
    return pings


async def test_the_conversation_socket_closes_4401_at_the_next_tick_after_exp(
    provider, beating, clock
):
    a, _b, conv = await database_sync_to_async(_setup)()
    token, exp = await _mint(provider, a)
    sock = await _connect(token, f"/ws/chat/{conv.id}")
    assert sock.connected
    assert await _alive_for(sock, 1.5) >= 1

    clock.at(exp)
    code, _frames = await _until_closed(sock, TICKS)
    assert code == CLOSE_UNAUTHENTICATED


async def test_the_inbox_socket_closes_4401_at_the_next_tick_after_exp(
    provider, beating, clock
):
    a, _b, _conv = await database_sync_to_async(_setup)()
    token, exp = await _mint(provider, a)
    sock = await _connect(token, "/ws/chat/inbox")
    assert sock.connected
    assert await _alive_for(sock, 1.5) >= 1

    clock.at(exp)
    code, _frames = await _until_closed(sock, TICKS)
    assert code == CLOSE_UNAUTHENTICATED


async def test_a_send_after_exp_is_not_processed(provider, clock):
    from stapel_chat.models import Message

    a, _b, conv = await database_sync_to_async(_setup)()
    token, exp = await _mint(provider, a)
    sock = await _connect(token, f"/ws/chat/{conv.id}")
    assert sock.connected

    clock.at(exp)
    await sock.send("send", {"body": "after expiry", "client_msg_id": "late"})
    code, frames = await _until_closed(sock, 2)
    assert code == CLOSE_UNAUTHENTICATED
    assert [f.type for f in frames if f.type == wire.LIVE] == []
    stored = await database_sync_to_async(
        Message.objects.filter(conversation=conv, client_msg_id="late").count
    )()
    assert stored == 0


async def test_one_second_before_exp_both_sockets_live(provider, beating, clock):
    a, _b, conv = await database_sync_to_async(_setup)()
    token, exp = await _mint(provider, a)
    thread = await _connect(token, f"/ws/chat/{conv.id}")
    inbox = await _connect(token, "/ws/chat/inbox")
    assert thread.connected and inbox.connected
    await _subscribed(thread)

    clock.at(exp - 1)
    await asyncio.gather(_alive_for(thread, TICKS), _alive_for(inbox, TICKS))
    await thread.send("send", {"body": "still valid", "client_msg_id": "ok"})
    while (frame := await thread.receive(timeout=3)).type != wire.LIVE:
        pass  # presence and other signals are not the subject here
    assert frame.payload["body"] == "still valid"
    await thread.close()
    await inbox.close()


async def test_a_real_short_token_expires_on_the_wall_clock_and_cannot_reconnect(
    provider, beating, settings
):
    """No clock fakes at all: a two-second token, real time, real handshake."""
    a, _b, conv = await database_sync_to_async(_setup)()
    settings.JWT_ACCESS_TOKEN_LIFETIME = 2
    provider.reset()
    token, exp = await _mint(provider, a)
    sock = await _connect(token, f"/ws/chat/{conv.id}")
    assert sock.connected

    code, _frames = await _until_closed(sock, (exp - time.time()) + TICKS)
    assert code == CLOSE_UNAUTHENTICATED
    assert time.time() >= exp

    for path in (f"/ws/chat/{conv.id}", "/ws/chat/inbox"):
        again = await _connect(token, path)
        assert not again.connected, path
        assert again.close_code == CLOSE_UNAUTHENTICATED, path
