"""REST and the socket refuse the same things.

``ACTIONS`` maps what a client can do in a conversation to how it is done on
each transport; ``CLOSED`` lists the ways a conversation is closed to somebody
who still has a participant row. Every action is walked against every closure on
both. A socket frame or a REST route that is not in ``ACTIONS`` fails the test.
"""
import ast
import asyncio
import uuid
from pathlib import Path

import pytest
from channels.db import database_sync_to_async
from channels.testing.websocket import WebsocketCommunicator
from stapel_realtime import envelope as wire
from stapel_realtime.testing import StreamClient

from stapel_chat import consumers, cutoff, realtime, services
from stapel_chat.models import Conversation, ConversationParticipant, Message
from stapel_chat.scope import DefaultScopeProvider

from .space import URL, join, suspend
from .test_realtime import _subscribed

pytestmark = pytest.mark.usefixtures("workspaces")

HEADER = "X-Test-Scope"


class NoGroups(DefaultScopeProvider):
    """A host that closed a kind in its own filter."""

    def filter(self, queryset, request):
        return queryset.exclude(kind="group")


class HeaderScope(DefaultScopeProvider):
    """The active scope travels in a header, which a browser's socket lacks."""

    members: set = set()

    def resolve(self, request):
        return request.headers.get(HEADER, "")

    def filter(self, queryset, request):
        return queryset.filter(scope_key=self.resolve(request))

    def is_scope_member(self, user, scope_key):
        return (user.username, scope_key) in self.members


def _refuse(initiator, target_id, context):
    return context.action != "send"


# action -> (REST call, socket frame); None = this transport has no such thing.
ACTIONS = {
    "read": (lambda c, b, m: c.get(f"{b}/messages"), wire.HELLO),
    "send": (
        lambda c, b, m: c.post(f"{b}/messages", {"body": "late"}, format="json"),
        (consumers.SEND, lambda m: {"body": "late", "client_msg_id": uuid.uuid4().hex}),
    ),
    "edit": (
        lambda c, b, m: c.patch(f"{b}/messages/{m.pk}", {"body": "late"}, format="json"),
        (consumers.EDIT, lambda m: {"message_id": str(m.pk), "body": "late"}),
    ),
    "delete": (
        lambda c, b, m: c.delete(f"{b}/messages/{m.pk}"),
        (consumers.DELETE, lambda m: {"message_id": str(m.pk)}),
    ),
    "receipt": (
        lambda c, b, m: c.post(f"{b}/read", {"upto_seq": 9}, format="json"),
        (consumers.READ, lambda m: {"upto_seq": 9}),
    ),
    "delivered": (None, (consumers.DELIVERED, lambda m: {"upto_seq": 9})),
    "typing": (
        lambda c, b, m: c.post(f"{b}/activity", {"state": "typing"}, format="json"),
        (consumers.ACTIVITY, lambda m: {"state": "typing"}),
    ),
}

#: A lease on the caller's own screen: nothing is read, written or sent.
NOT_A_DOOR = {consumers.VIEWING}

#: REST only; the socket has no frame for them. None writes a message's text.
REST_ONLY = {
    "chat-capabilities", "chat-conversations", "chat-conversation-detail",
    "chat-message-attachment", "chat-message-hide", "chat-message-unhide",
    "chat-message-move", "chat-conversation-rejoin", "chat-conversation-clear",
    "chat-support-queue", "chat-support-assign", "chat-support-resolve",
    "chat-support-reopen",
}
ON_BOTH = {
    "chat-conversation-messages", "chat-message-detail", "chat-conversation-read",
    "chat-conversation-activity",
}


def _boundary(world, settings):
    from django.core.cache import cache

    suspend(world["gone"])
    cache.clear()  # the answer signals may use for SIGNAL_ANSWER_S seconds


def _kind(world, settings):
    settings.STAPEL_CHAT = {"CHAT_KINDS": ["direct", "support"]}


def _kind_hidden(world, settings):
    settings.STAPEL_CHAT = {
        "CHAT_KINDS": ["direct", "support"], "DISABLED_KINDS_READABLE": False,
    }


def _host_filter(world, settings):
    settings.STAPEL_CHAT = {"SCOPE_PROVIDER": f"{__name__}.NoGroups"}


def _authorizer(world, settings):
    settings.STAPEL_CHAT = {"DIRECT_MESSAGE_AUTHORIZER": f"{__name__}._refuse"}


ROOM_TYPES = {"SUBJECT_TYPES": {"post": {"label": "Post"}}}


def _unregistered(world, settings):
    settings.STAPEL_CHAT = {"SUBJECT_TYPES": {}}


# closure -> (thread, how it closes, REST status of a send, socket code of a
# send or None where the socket is not admitted, is the history readable)
CLOSED = {
    "workspace boundary": ("group", _boundary, 403, None, True),
    "disabled kind": ("group", _kind, 403, consumers.ERROR_KIND_DISABLED, True),
    "hidden kind": ("group", _kind_hidden, 404, None, False),
    "host filter": ("group", _host_filter, 404, None, False),
    "authorizer": ("direct", _authorizer, 403, consumers.ERROR_SEND_REFUSED, True),
    "unregistered type": ("room", _unregistered, 404, None, False),
}


def test_every_frame_and_every_route_is_listed():
    from stapel_chat.urls_v1 import urlpatterns

    listed = {f[0] for _r, f in ACTIONS.values() if isinstance(f, tuple)}
    ours = {
        value for name, value in vars(consumers).items()
        if name.isupper() and isinstance(value, str) and not name.startswith("ERROR_")
        and value in consumers.ChatConsumer.frame_handlers(consumers.ChatConsumer())
    }
    assert ours == listed | NOT_A_DOOR
    # Whatever writes is asked again on every frame.
    assert consumers.ChatConsumer.reauthorize_frames == listed
    assert {p.name for p in urlpatterns} == REST_ONLY | ON_BOTH


def test_a_mark_is_written_in_one_place():
    """The place that disconnects. The other writer is a row being inserted,
    whose person could not have subscribed, and a merge keeps a mark there is."""
    root = Path(cutoff.__file__).parent
    writers = set()
    for path in root.glob("*.py"):
        for func in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(func, ast.FunctionDef):
                continue
            for node in ast.walk(func):
                values = []
                if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "update":
                    values = [k.value for k in node.keywords if k.arg == "cut_seq"]
                elif isinstance(node, ast.Assign) and any(
                    getattr(t, "attr", "") == "cut_seq" for t in node.targets
                ):
                    values = [node.value]
                if any(not (isinstance(v, ast.Constant) and v.value is None) for v in values):
                    writers.add((path.stem, func.name))
    assert writers == {
        ("cutoff", "_mark"), ("signals", "start_unconfirmed"),
        ("actions", "_merge_participations"),
    }


def _world(kind, settings=None):
    from stapel_workspaces.models import Workspace

    from stapel_chat.conftest import _make_user

    me, mate, gone = (_make_user(n, f"{n}@x.com") for n in ("me", "mate", "gone"))
    ours = Workspace.objects.create(name="A", slug="a", owner=me)
    for user in (me, mate, gone):
        join(ours, user)
    if kind == "direct":
        conv = services.create_direct(owner=me, other_user_id=gone.pk)
    elif kind == "room":
        settings.STAPEL_CHAT = ROOM_TYPES
        conv, _made = services.open_subject_room(
            scope_key="", subject_type="post", subject_key="1", title="t", creator=me
        )
        services.room_participant(conv, gone)
    else:
        conv = services.create_group(owner=me, participant_ids=[mate.pk, gone.pk])
    first = services.post_message(conversation=conv, sender=gone, body="before")
    return {"me": me, "gone": gone, "conv": conv, "msg": first}


def _state(world):
    """What a write would have changed, for anybody but its author."""
    return (
        list(Message.objects.order_by("seq").values_list("body", "deleted_at")),
        Conversation.objects.get(pk=world["conv"].pk).last_seq,
    )


@pytest.fixture
def signals(monkeypatch):
    sent = []
    monkeypatch.setattr(realtime, "_signal", lambda s, t, p: sent.append(t))
    return sent


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("closure", sorted(CLOSED))
@pytest.mark.parametrize("action", sorted(ACTIONS))
def test_rest_refuses(closure, action, settings, api_client, signals):
    kind, close, status, _code, readable = CLOSED[closure]
    call = ACTIONS[action][0]
    if call is None:
        return
    world = _world(kind, settings)
    close(world, settings)
    before, base = _state(world), f"{URL}/{world['conv'].pk}"
    signals.clear()
    api_client.force_authenticate(user=world["gone"])
    answer = call(api_client, base, world["msg"])
    if action == "read":
        assert answer.status_code == (200 if readable else 404)
    elif action in ("send", "edit"):
        assert answer.status_code == status, answer.content
    elif action == "delete" and closure == "authorizer":
        return  # one's own words may always be taken back from a live thread
    assert _state(world) == before
    if closure != "authorizer":
        assert not set(signals) & {realtime.SIGNAL_ACTIVITY, realtime.SIGNAL_READ}


async def _open(conv, user, headers=()):
    comm = WebsocketCommunicator(
        consumers.ChatConsumer.as_asgi(), f"/ws/chat/{conv.pk}", headers=list(headers)
    )
    comm.scope["url_route"] = {"kwargs": {"conversation_id": str(conv.pk)}}
    comm.scope["user"] = user
    connected, code = await comm.connect()
    return StreamClient(comm, connected=connected, close_code=code)


async def _drain(sock):
    """Every frame until the socket is silent or closed."""
    frames = []
    try:
        while True:
            frames.append(await sock.receive(timeout=0.5))
    except (Exception, asyncio.CancelledError):  # noqa: BLE001 — silence, or a close
        return frames


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("closure", sorted(CLOSED))
@pytest.mark.parametrize("action", sorted(ACTIONS))
@pytest.mark.parametrize("opened", ["before", "after"])
async def test_the_socket_refuses(closure, action, opened, settings, signals):
    """``before``: the socket was open when the conversation closed."""
    db = database_sync_to_async
    kind, close, _status, code, readable = CLOSED[closure]
    world = await db(_world)(kind, settings)
    if opened == "before":
        sock = await _open(world["conv"], world["gone"])
        assert sock.connected
        await _subscribed(sock)
        await db(close)(world, settings)
        if closure == "workspace boundary":
            # The others go on, which is what cuts and disconnects.
            await db(services.post_message)(
                conversation=world["conv"], sender=world["me"], body="late"
            )
    else:
        await db(close)(world, settings)
        if closure == "workspace boundary":
            await db(services.post_message)(
                conversation=world["conv"], sender=world["me"], body="late"
            )
        sock = await _open(world["conv"], world["gone"])
        assert sock.connected is (code is not None)
        if not sock.connected:
            return
    before = await db(_state)(world)
    signals.clear()
    frame = ACTIONS[action][1]
    if action == "read":
        if opened == "before":
            return  # the open socket has read it; what comes later is below
        await sock.send(wire.HELLO, {"last_seq": 0})
        seen = await _drain(sock)
        assert readable and "late" not in str([f.payload for f in seen])
        return
    try:
        await sock.send(frame[0], frame[1](world["msg"]))
    except (Exception, asyncio.CancelledError):  # noqa: BLE001 — already closed
        pass
    seen = await _drain(sock)
    if action == "delete" and closure == "authorizer":
        return
    assert await db(_state)(world) == before
    if code is not None and action in ("send", "edit"):
        assert [f.payload["code"] for f in seen if f.type == wire.ERROR] == [code]
    if closure != "authorizer":
        assert not set(signals) & {
            realtime.SIGNAL_ACTIVITY, realtime.SIGNAL_READ, realtime.SIGNAL_DELIVERED,
        }


# ── the scope of a socket ────────────────────────────────────────────────


@pytest.mark.django_db
def test_a_socket_without_the_scope_header_asks_for_membership(settings, workspaces):
    world = _world("group")
    Conversation.objects.update(scope_key="s1")
    settings.STAPEL_CHAT = {"SCOPE_PROVIDER": f"{__name__}.HeaderScope"}
    pk, gone = world["conv"].pk, world["gone"]
    named = {"headers": [(HEADER.lower().encode(), b"s1")]}
    HeaderScope.members = {("gone", "s1")}
    assert consumers._is_participant(pk, gone.pk, {})
    assert consumers._is_participant(pk, gone.pk, named)
    HeaderScope.members = set()
    assert not consumers._is_participant(pk, gone.pk, {})


@pytest.mark.django_db
def test_a_support_customer_needs_no_scope_membership(settings, user):
    conv = services.create_support(customer=user, scope_key="s1")
    settings.STAPEL_CHAT = {"SCOPE_PROVIDER": f"{__name__}.HeaderScope"}
    HeaderScope.members = set()
    assert consumers._is_participant(conv.pk, user.pk, {})


@pytest.mark.django_db
def test_a_scope_provider_with_no_answer_closes_retryable(settings, monkeypatch):
    from stapel_core.django.api.permissions import MandateUnavailable

    world = _world("group")

    def down(self, queryset, request):
        raise MandateUnavailable()

    monkeypatch.setattr(DefaultScopeProvider, "filter", down)
    with pytest.raises(MandateUnavailable):
        consumers._is_participant(world["conv"].pk, world["gone"].pk, {})


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("transport", ["rest", "socket"])
async def test_an_owner_means_nothing_while_the_boundary_is_off(
    transport, settings, api_client, capsys
):
    from django.core.management import call_command
    from django.utils import timezone

    db = database_sync_to_async
    world = await db(_world)("group")
    settings.STAPEL_CHAT = {"WORKSPACE_BOUNDARY": "off"}

    def prepare():
        # No owner stored, and none that could be derived.
        ConversationParticipant.objects.update(
            created_at=timezone.now(), via_workspace=None
        )
        Message.objects.all().delete()
        Conversation.objects.update(owner=None)
        call_command("chat_audit_workspace_boundary")

    await db(prepare)()
    # The operator sees the number before turning the rule on.
    assert "groups without a derivable owner: 1 of 1" in capsys.readouterr().out
    if transport == "rest":
        api_client.force_authenticate(user=world["gone"])
        answer = await db(api_client.post)(
            f"{URL}/{world['conv'].pk}/messages", {"body": "x"}, format="json"
        )
        assert answer.status_code == 201
    else:
        sock = await _open(world["conv"], world["gone"])
        await _subscribed(sock)
        await sock.send(consumers.SEND, {"body": "x"})
        await _drain(sock)
    assert await db(Message.objects.filter(body="x").count)() == 1
    conv = await db(Conversation.objects.get)(pk=world["conv"].pk)
    assert conv.owner_id is None


# ── a disabled kind ──────────────────────────────────────────────────────


@pytest.mark.django_db
def test_a_disabled_kind_keeps_its_history_unless_the_host_hides_it(settings, api_client):
    world = _world("group")
    api_client.force_authenticate(user=world["gone"])
    _kind(world, settings)
    (row,) = api_client.get(URL).json()["items"]
    assert (row["can_post"], row["last_message"]["body_preview"]) == (False, "before")
    refused = api_client.post(
        f"{URL}/{row['id']}/messages", {"body": "x"}, format="json"
    )
    assert refused.json()["localizable_error"] == "error.403.chat_kind_disabled"
    # Leaving and clearing are the reader's own.
    assert api_client.delete(f"{URL}/{row['id']}").status_code == 204
    _kind_hidden(world, settings)
    assert api_client.get(f"{URL}?left=true").json()["items"] == []
    assert api_client.get(f"{URL}/{row['id']}").status_code == 404


@pytest.mark.django_db(transaction=True)
def test_a_line_on_nobody_s_behalf_is_stored_and_not_sent(settings, monkeypatch):
    world = _world("group")
    sent = []
    monkeypatch.setattr(realtime, "broadcast_message", lambda *a, **k: sent.append(a))
    _kind(world, settings)
    services.post_system_message(world["conv"].pk, "chat.call.ended")
    assert Message.objects.count() == 2 and sent == []


@pytest.mark.django_db
def test_a_room_is_not_an_ad_hoc_group(settings, user):
    room = services.create_room(scope_key="", creator=user)
    settings.STAPEL_CHAT = {"CHAT_KINDS": ["direct"], "DISABLED_KINDS_READABLE": False}
    services.post_message(conversation=room, sender=user, body="hi")
    assert consumers._is_participant(room.pk, user.pk)


@pytest.mark.django_db
def test_the_audit_counts_disabled_kinds(settings, capsys):
    from django.core.management import call_command

    world = _world("group")
    _kind(world, settings)
    call_command("chat_audit_workspace_boundary", "--verbose")
    out = capsys.readouterr().out
    assert "group threads, a kind not in CHAT_KINDS: 1 of 1" in out
    assert str(world["conv"].pk) in out
    assert ConversationParticipant.objects.count() == 3
