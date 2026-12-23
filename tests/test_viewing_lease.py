"""The direct push is skipped only while a client says the thread is on screen.

``viewing {"active": true}`` sets a short lease, repeating it renews the lease,
and ``{"active": false}``, the socket closing or the lease running out ends it.
Everything uncertain ends in a delivered push.
"""
import time

import pytest
from channels.db import database_sync_to_async

from stapel_chat import presence, services
from stapel_chat.checks import check_viewing_lease
from stapel_chat.conftest import _make_user
from stapel_chat.models import Conversation, ConversationParticipant

from .shared_cache import DEAD_CACHES, SHARED_CACHES
from .test_direct_message_push import ON, _direct, _who, pair, sent  # noqa: F401
from .test_realtime import _open, _subscribed


@pytest.fixture(autouse=True)
def _on(settings):
    settings.STAPEL_CHAT = ON
    settings.CACHES = SHARED_CACHES


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = time.time()

    monkeypatch.setattr("stapel_chat.presence._epoch", lambda: Clock.now)
    return Clock


pytestmark = pytest.mark.django_db(transaction=True)


def _say(conv, sender, body="hi"):
    return services.post_message(conversation=conv, sender=sender, body=body)


def test_a_thread_on_screen_gets_no_push_until_it_is_off_screen(pair, sent):  # noqa: F811
    ann, ben = pair
    conv = _direct(ann, ben)
    presence.start_viewing(ben.pk, conv.pk, "s1")
    _say(conv, ann)
    assert sent == []
    # The sender's own screen says nothing about the recipient's.
    presence.start_viewing(ann.pk, conv.pk, "s2")
    presence.stop_viewing(ben.pk, conv.pk, "s1")
    _say(conv, ann)
    assert _who(sent) == [("chat_direct_message", str(ben.pk))]


def test_the_lease_expires_unless_the_client_repeats_the_signal(pair, sent, clock):  # noqa: F811
    ann, ben = pair
    conv = _direct(ann, ben)
    presence.start_viewing(ben.pk, conv.pk, "s1")
    for _ in range(3):  # the documented cadence
        clock.now += 4
        presence.start_viewing(ben.pk, conv.pk, "s1")
    clock.now += 9  # 21 s after the first signal, 9 s after the last
    _say(conv, ann)
    assert sent == []
    clock.now += 2
    _say(conv, ann)
    assert len(sent) == 1


def test_the_lease_length_is_a_setting(pair, sent, settings, clock):  # noqa: F811
    ann, ben = pair
    settings.STAPEL_CHAT = {**ON, "VIEWING_LEASE_S": 5}
    conv = _direct(ann, ben)
    presence.start_viewing(ben.pk, conv.pk, "s1")
    clock.now += 6
    _say(conv, ann)
    assert len(sent) == 1


def test_one_of_two_devices_leaving_keeps_the_other_s_lease(pair, sent):  # noqa: F811
    ann, ben = pair
    conv = _direct(ann, ben)
    presence.start_viewing(ben.pk, conv.pk, "s1")
    presence.start_viewing(ben.pk, conv.pk, "s2")
    presence.stop_viewing(ben.pk, conv.pk, "s1")
    _say(conv, ann)
    assert sent == []


def test_another_thread_on_screen_does_not_suppress(pair, sent):  # noqa: F811
    ann, ben = pair
    conv = _direct(ann, ben)
    other = services.create_group(owner=ann, participant_ids=[ben.pk])
    presence.start_viewing(ben.pk, other.pk, "s1")
    _say(conv, ann)
    assert len(sent) == 1


@pytest.mark.parametrize("mention, expected", [(False, "chat_reply"), (True, "chat_mention")])
def test_a_reply_or_mention_is_never_suppressed(pair, sent, mention, expected):  # noqa: F811
    ann, ben = pair
    conv = _direct(ann, ben)
    parent = _say(conv, ben, "q")
    sent.clear()
    presence.start_viewing(ben.pk, conv.pk, "s1")
    services.post_message(
        conversation=conv, sender=ann, body="a", reply_to=parent,
        mention_ids=[str(ben.pk)] if mention else (),
    )
    assert _who(sent) == [(expected, str(ben.pk))]


# ── uncertainty delivers ─────────────────────────────────────────────────


def test_a_cache_outage_delivers_and_never_raises(pair, sent, settings):  # noqa: F811
    ann, ben = pair
    conv = _direct(ann, ben)
    settings.CACHES = DEAD_CACHES
    presence.start_viewing(ben.pk, conv.pk, "s1")
    _say(conv, ann)
    presence.stop_viewing(ben.pk, conv.pk, "s1")
    assert len(sent) == 1


def test_a_viewing_check_that_raises_delivers(pair, sent, monkeypatch, caplog):  # noqa: F811
    ann, ben = pair
    conv = _direct(ann, ben)
    monkeypatch.setattr("stapel_chat.presence.is_viewing", lambda *a: 1 / 0)
    _say(conv, ann)
    assert len(sent) == 1
    assert "viewing check" in caplog.text


@pytest.mark.parametrize("doc", ["yes", 1, ["s1"], {"s1": True}, {"s1": "later"}, {"s1": None}])
def test_a_lease_nobody_can_read_delivers(pair, sent, doc):  # noqa: F811
    ann, ben = pair
    conv = _direct(ann, ben)
    presence._viewing_cache().set(presence._viewing_key(ben.pk, conv.pk), doc)
    _say(conv, ann)
    assert len(sent) == 1


@pytest.mark.parametrize("backend", ["locmem.LocMemCache", "dummy.DummyCache"])
def test_a_cache_no_other_process_sees_never_suppresses(pair, sent, settings, backend):  # noqa: F811
    ann, ben = pair
    settings.CACHES = {"default": {"BACKEND": f"django.core.cache.backends.{backend}"}}
    conv = _direct(ann, ben)
    presence.start_viewing(ben.pk, conv.pk, "s1")
    _say(conv, ann)
    assert len(sent) == 1
    assert presence.viewing_lease_s() == 0
    assert [i.id for i in check_viewing_lease(None)] == ["stapel_chat.W010"]


def test_the_cache_check_is_silent_where_nothing_depends_on_it(settings):
    assert check_viewing_lease(None) == []  # shared
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    settings.STAPEL_CHAT = {}
    assert check_viewing_lease(None) == []  # no direct push
    settings.STAPEL_CHAT = {**ON, "VIEWING_LEASE_S": 0}
    assert check_viewing_lease(None) == []  # suppression declared off


@pytest.mark.parametrize("bad", [-1, "soon", True])
def test_a_lease_that_is_not_a_number_of_seconds_is_an_error(settings, bad):
    settings.STAPEL_CHAT = {"VIEWING_LEASE_S": bad}
    assert [i.id for i in check_viewing_lease(None)] == ["stapel_chat.E024"]


@pytest.mark.parametrize("bad", [-1, "soon", True, None])
def test_a_bad_lease_falls_back_to_the_default(pair, api_client, settings, bad):  # noqa: F811
    settings.STAPEL_CHAT = {**ON, "VIEWING_LEASE_S": bad}
    api_client.force_authenticate(user=pair[0])
    answer = api_client.get("/chat/api/v1/capabilities")
    assert answer.status_code == 200 and answer.json()["viewing_lease_s"] == 10


def test_the_lease_is_read_from_the_environment(settings, monkeypatch):
    from stapel_chat.conf import chat_settings

    settings.STAPEL_CHAT = {}
    monkeypatch.setenv("VIEWING_LEASE_S", "40")
    chat_settings.reload()
    assert chat_settings.VIEWING_LEASE_S == 40
    monkeypatch.delenv("VIEWING_LEASE_S")
    chat_settings.reload()
    assert chat_settings.VIEWING_LEASE_S == 10


@pytest.mark.parametrize("config, expected", [
    (ON, 10), ({**ON, "VIEWING_LEASE_S": 40}, 40), ({**ON, "VIEWING_LEASE_S": 0}, 0), ({}, 0),
])
def test_capabilities_tell_the_client_the_lease(
    pair, api_client, settings, config, expected  # noqa: F811
):
    settings.STAPEL_CHAT = config
    api_client.force_authenticate(user=pair[0])
    assert api_client.get("/chat/api/v1/capabilities").json()["viewing_lease_s"] == expected


# ── the read marker ──────────────────────────────────────────────────────


def test_a_message_read_before_its_push_went_out_is_not_pushed(pair, sent):  # noqa: F811
    from django.db import transaction

    ann, ben = pair
    conv = _direct(ann, ben)
    with transaction.atomic():
        msg = _say(conv, ann)
        services.mark_read(conversation=conv, user=ben, upto_seq=msg.seq)
    assert sent == []


def test_an_overshooting_read_marker_never_silences_the_thread(pair, sent):  # noqa: F811
    ann, ben = pair
    conv = _direct(ann, ben)
    _say(conv, ann)
    sent.clear()
    services.mark_read(conversation=conv, user=ben, upto_seq=2**31 - 1)
    for _ in range(3):
        _say(conv, ann)
    assert len(sent) == 3


def test_a_stored_marker_past_the_thread_s_end_is_not_believed(pair, sent):  # noqa: F811
    ann, ben = pair
    conv = _direct(ann, ben)
    ConversationParticipant.objects.filter(conversation=conv, user=ben).update(
        last_read_seq=2**31 - 1
    )
    _say(conv, ann)
    assert len(sent) == 1
    assert Conversation.objects.get(pk=conv.pk).last_seq == 1


# ── the frame ────────────────────────────────────────────────────────────


def _setup():
    a = _make_user("sam", "sam@example.com")
    b = _make_user("tia", "tia@example.com")
    return a, b, _direct(a, b)


async def _settle(sock):
    """Read through a pong, so every frame sent before it was handled."""
    await sock.send("ping", {})
    while (await sock.receive_raw(timeout=3)).type != "pong":
        pass


@pytest.mark.asyncio
async def test_a_subscribed_socket_alone_does_not_suppress(sent):  # noqa: F811
    """A client that never sends the signal always gets the push."""
    ann, ben, conv = await database_sync_to_async(_setup)()
    sock = await _subscribed(await _open(conv.pk, ben))
    await _settle(sock)
    await database_sync_to_async(_say)(conv, ann)
    assert len(sent) == 1
    await sock.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["frame", "close"])
async def test_the_frame_suppresses_until_it_is_withdrawn(sent, ending):  # noqa: F811
    ann, ben, conv = await database_sync_to_async(_setup)()
    sock = await _subscribed(await _open(conv.pk, ben))
    await sock.send("viewing", {"active": True})
    await _settle(sock)
    await database_sync_to_async(_say)(conv, ann)
    assert sent == []
    if ending == "frame":
        await sock.send("viewing", {"active": False})
        await _settle(sock)
    else:
        await sock.close()
    await database_sync_to_async(_say)(conv, ann)
    assert _who(sent) == [("chat_direct_message", str(ben.pk))]
    if ending == "frame":
        await sock.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"active": "yes"}, {"active": 1}])
async def test_a_malformed_viewing_frame_is_refused_and_sets_nothing(sent, payload):  # noqa: F811
    ann, ben, conv = await database_sync_to_async(_setup)()
    sock = await _subscribed(await _open(conv.pk, ben))
    await sock.send("viewing", payload)
    frame = await sock.receive_raw(timeout=3)
    while frame.type != "error":
        frame = await sock.receive_raw(timeout=3)
    assert frame.payload["code"] == "bad_envelope"
    assert presence.is_viewing(ben.pk, conv.pk) is False
    await sock.close()


@pytest.mark.asyncio
async def test_a_dead_cache_does_not_cost_the_socket(settings):
    _ann, ben, conv = await database_sync_to_async(_setup)()
    settings.CACHES = DEAD_CACHES
    sock = await _subscribed(await _open(conv.pk, ben))
    await sock.send("viewing", {"active": True})
    await _settle(sock)
    await sock.close()


async def _viewed(conv, user):
    """An open socket of ``user`` that has said the thread is on screen."""
    sock = await _subscribed(await _open(conv.pk, user))
    await sock.send("viewing", {"active": True})
    await _settle(sock)
    return sock


@pytest.fixture
def consumers(monkeypatch):
    """The live server-side consumers, in the order they signalled."""
    from stapel_chat.consumers import ChatConsumer

    out, real = [], ChatConsumer.on_viewing

    async def _spy(self, frame):
        out.append(self)
        await real(self, frame)

    monkeypatch.setattr(ChatConsumer, "on_viewing", _spy)
    return out


@pytest.mark.asyncio
async def test_a_server_side_close_ends_the_lease_without_the_peer(consumers):
    """The peer may never answer the close, so nothing waits for it."""
    _ann, ben, conv = await database_sync_to_async(_setup)()
    sock = await _viewed(conv, ben)
    assert presence.is_viewing(ben.pk, conv.pk)
    await consumers[0].close(code=4403)
    assert presence.is_viewing(ben.pk, conv.pk) is False
    await sock.close()


@pytest.mark.asyncio
async def test_a_consumer_that_dies_of_an_error_ends_the_lease(monkeypatch):
    """Channels runs no ``disconnect`` after a handler raised."""
    import asyncio

    _ann, ben, conv = await database_sync_to_async(_setup)()
    sock = await _viewed(conv, ben)

    def _boom(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr("stapel_chat.consumers._do_activity", _boom)
    await sock.send("activity", {"state": "typing"})
    for _ in range(100):
        if not presence.is_viewing(ben.pk, conv.pk):
            break
        await asyncio.sleep(0.02)
    assert presence.is_viewing(ben.pk, conv.pk) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["frame", "client", "server"])
async def test_one_connection_ends_only_its_own_lease(sent, consumers, ending):  # noqa: F811
    """Another device of the same user, and the other user, keep theirs."""
    ann, ben, conv = await database_sync_to_async(_setup)()
    phone, laptop, hers = [await _viewed(conv, u) for u in (ben, ben, ann)]
    if ending == "frame":
        await phone.send("viewing", {"active": False})
        await _settle(phone)
    elif ending == "client":
        await phone.close()
    else:
        await consumers[0].close(code=4403)
    assert presence.is_viewing(ben.pk, conv.pk)
    assert presence.is_viewing(ann.pk, conv.pk)
    await database_sync_to_async(_say)(conv, ann)
    assert sent == []

    await laptop.send("viewing", {"active": False})
    await _settle(laptop)
    assert presence.is_viewing(ben.pk, conv.pk) is False
    assert presence.is_viewing(ann.pk, conv.pk)
    for sock in (laptop, hers) if ending == "client" else (phone, laptop, hers):
        await sock.close()
