"""Access-restricted subject rooms: every path, every actor.

A room about a subject reads by the subject type's access policy
(``stapel_chat.access``): ``restricted`` (participants the host names plus
capability holders), ``staff`` (capability holders only) or ``scope`` (the
whole scope, the 0.13 room). The matrix below walks each door a room is
reached by with each actor and asserts the answer by status and key.
"""
import pytest
from channels.db import database_sync_to_async
from channels.testing.websocket import WebsocketCommunicator
from django.test import override_settings
from stapel_core.comm import function, function_registry
from stapel_realtime import envelope as wire
from stapel_realtime.close_codes import CLOSE_FORBIDDEN, CLOSE_REVOKED
from stapel_realtime.testing import StreamClient

from stapel_chat import access, realtime, services
from stapel_chat.consumers import ChatConsumer, _is_participant
from stapel_chat.models import Message
from stapel_chat.scope import ScopeProvider
from stapel_chat.subjects import (
    InvalidSubjectPolicy,
    register_subject_type,
    reset_subject_types,
)

SCOPE = "ws-1"
URL = "/chat/api/v1/conversations"
READ_CAP = "requests.process"
WRITE_CAP = "rooms.post"
ACCESS_FN = "tests.request_access"


class AccessScope(ScopeProvider):
    """One workspace; membership and capabilities from class-level sets."""

    members: set = set()
    caps: set = set()  # {(user id, capability)}

    def resolve(self, request):
        return SCOPE

    def filter(self, queryset, request):
        return queryset.filter(scope_key=SCOPE)

    def can_operate(self, request, conversation=None):
        return False

    def is_scope_member(self, user, scope_key):
        return scope_key == SCOPE and str(user.pk) in self.members

    def can_manage_rooms(self, request, scope_key):
        return False

    def holds_capability(self, user, scope_key, capability):
        return scope_key == SCOPE and (str(user.pk), capability) in self.caps


class Policies:
    """What the host's access function answers, keyed by subject key."""

    table: dict = {}
    calls: list = []
    fail = False


def _install_access_function():
    function_registry._providers.pop(ACCESS_FN, None)

    @function(ACCESS_FN)
    def _access(payload):
        Policies.calls.append(payload)
        if Policies.fail:
            raise ConnectionError("host down")
        return {
            "policies": {
                k: Policies.table[k] for k in payload["keys"] if k in Policies.table
            }
        }


def _make(username):
    from django.contrib.auth import get_user_model

    return get_user_model().objects.create_user(
        username=username, email=f"{username}@example.com", password="x"
    )


@pytest.fixture
def actors(db):
    return {
        "author": _make("author"),
        "staff": _make("staff"),
        "member": _make("member"),
        "outsider": _make("outsider"),
    }


@pytest.fixture(autouse=True)
def access_scope(settings, actors):
    settings.STAPEL_CHAT = {"SCOPE_PROVIDER": "tests.test_room_access.AccessScope"}
    AccessScope.members = {
        str(actors[n].pk) for n in ("author", "staff", "member")
    }
    AccessScope.caps = {(str(actors["staff"].pk), READ_CAP)}
    reset_subject_types()
    register_subject_type("post", {"card_function": "posts.subject_cards"})
    register_subject_type(
        "request",
        {"card_function": "posts.subject_cards", "access_function": ACCESS_FN},
    )
    register_subject_type(
        "request_notes",
        {
            "card_function": "posts.subject_cards",
            "access": {"mode": "staff", "read_capability": READ_CAP},
        },
    )
    Policies.table = {}
    Policies.calls = []
    Policies.fail = False
    _install_access_function()
    yield
    reset_subject_types()
    function_registry._providers.pop(ACCESS_FN, None)


def _client(user):
    from rest_framework.test import APIClient

    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _restricted_room(actors, key="7", **extra):
    Policies.table[key] = {
        "mode": "restricted",
        "participants": [str(actors["author"].pk)],
        "read_capability": READ_CAP,
        **extra,
    }
    room, _ = services.open_subject_room(
        scope_key=SCOPE, subject_type="request", subject_key=key,
        creator=actors["author"],
    )
    return room


def _notes_room(actors, key="7"):
    room, _ = services.open_subject_room(
        scope_key=SCOPE, subject_type="request_notes", subject_key=key
    )
    return room


def _err(response):
    return response.json().get("localizable_error")


# ── the matrix: path x actor ─────────────────────────────────────────────

RESTRICTED_READERS = {"author": True, "staff": True, "member": False, "outsider": False}
STAFF_READERS = {"author": False, "staff": True, "member": False, "outsider": False}


def _paths(room, msg):
    base = f"{URL}/{room.pk}"
    return {
        "detail": ("get", base, None),
        "history": ("get", f"{base}/messages", None),
        "send": ("post", f"{base}/messages", {"body": "hi"}),
        "read": ("post", f"{base}/read", {"upto_seq": 1}),
        "activity": ("post", f"{base}/activity", {"state": "typing"}),
        "clear": ("post", f"{base}/clear", None),
        "leave": ("delete", base, None),
        "rejoin": ("post", f"{base}/rejoin", None),
        "edit": ("patch", f"{base}/messages/{msg.pk}", {"body": "changed"}),
        "attachment": ("get", f"{base}/messages/{msg.pk}/attachments/0", None),
    }


@pytest.mark.django_db
@pytest.mark.parametrize("room_kind,readers", [
    ("restricted", RESTRICTED_READERS),
    ("staff", STAFF_READERS),
])
@pytest.mark.parametrize("path", [
    "detail", "history", "send", "read", "activity", "clear", "leave",
    "rejoin", "edit", "attachment",
])
@pytest.mark.parametrize("actor", ["author", "staff", "member", "outsider"])
def test_every_rest_door_answers_404_to_a_reader_the_policy_leaves_out(
    actors, room_kind, readers, path, actor
):
    room = _restricted_room(actors) if room_kind == "restricted" else _notes_room(actors)
    writer = actors["author"] if room_kind == "restricted" else actors["staff"]
    msg = services.post_message(conversation=room, sender=writer, body="private text")
    method, url, body = _paths(room, msg)[path]
    response = getattr(_client(actors[actor]), method)(url, body, format="json")
    if readers[actor]:
        # A reader is never told the room does not exist; what they may DO
        # there is the door's own business (edit is author-only, an
        # attachment index that does not exist is its own 404, etc.).
        assert response.status_code < 500, (path, actor, response.status_code)
        if response.status_code == 404:
            assert _err(response) != "error.404.chat_conversation_not_found"
    else:
        assert response.status_code == 404, (path, actor, response.status_code)
        assert _err(response) == "error.404.chat_conversation_not_found"
        assert b"private text" not in response.content


@pytest.mark.django_db
def test_a_reader_reads_the_history(actors):
    room = _restricted_room(actors)
    services.post_message(conversation=room, sender=actors["author"], body="my request")
    for name in ("author", "staff"):
        r = _client(actors[name]).get(f"{URL}/{room.pk}/messages")
        assert r.status_code == 200
        assert [m["body"] for m in r.json()["items"]] == ["my request"]


@pytest.mark.django_db
def test_an_open_scope_room_still_answers_403_to_a_non_member(actors):
    room, _ = services.open_subject_room(
        scope_key=SCOPE, subject_type="post", subject_key="1"
    )
    r = _client(actors["outsider"]).get(f"{URL}/{room.pk}")
    assert r.status_code == 403
    assert _err(r) == "error.403.chat_not_participant"
    assert _client(actors["member"]).get(f"{URL}/{room.pk}").status_code == 200


@pytest.mark.django_db
def test_a_scope_mode_answer_is_the_0_13_room(actors):
    Policies.table["9"] = {"mode": "scope"}
    room, _ = services.open_subject_room(
        scope_key=SCOPE, subject_type="request", subject_key="9"
    )
    r = _client(actors["member"]).get(f"{URL}/{room.pk}")
    assert r.status_code == 200
    assert r.json()["access_mode"] == "scope"
    assert r.json()["can_post"] is True


# ── lists, badges, search ────────────────────────────────────────────────


def _listed(user, **params):
    r = _client(user).get(URL, params)
    assert r.status_code == 200
    return {c["id"]: c for c in r.json()["items"]}


@pytest.mark.django_db
def test_a_restricted_room_is_on_no_list_but_its_readers(actors):
    room = _restricted_room(actors)
    notes = _notes_room(actors)
    services.post_message(conversation=room, sender=actors["author"], body="pothole by gate 3")
    assert str(room.pk) in _listed(actors["author"])
    assert str(notes.pk) not in _listed(actors["author"])
    staff = _listed(actors["staff"])
    assert {str(room.pk), str(notes.pk)} <= set(staff)
    assert staff[str(room.pk)]["access_mode"] == "restricted"
    assert staff[str(notes.pk)]["access_mode"] == "staff"
    member = _listed(actors["member"])
    assert str(room.pk) not in member and str(notes.pk) not in member
    # The badge, the unread chip and the search read the same list.
    assert str(room.pk) not in _listed(actors["member"], unread="true")
    assert str(room.pk) not in _listed(actors["member"], search="pothole")
    assert str(room.pk) in _listed(actors["staff"], search="pothole")
    assert _listed(actors["staff"], unread="true")[str(room.pk)]["unread_count"] == 1


@pytest.mark.django_db
def test_listing_does_not_mint_a_row_in_a_room_the_viewer_cannot_read(actors):
    from stapel_chat.models import ConversationParticipant

    room = _restricted_room(actors)
    _listed(actors["member"])
    assert not ConversationParticipant.objects.filter(
        conversation=room, user=actors["member"]
    ).exists()


@pytest.mark.django_db
def test_an_unresolvable_policy_hides_the_row_and_answers_503_on_the_door(actors):
    room = _restricted_room(actors)
    Policies.fail = True
    assert str(room.pk) not in _listed(actors["staff"])
    r = _client(actors["staff"]).get(f"{URL}/{room.pk}")
    assert r.status_code == 503
    assert _err(r) == "error.503.chat_access_unavailable"


@pytest.mark.django_db
def test_a_key_the_host_omits_is_closed_not_the_scope_default(actors):
    room = _restricted_room(actors)
    Policies.table.clear()
    assert _client(actors["member"]).get(f"{URL}/{room.pk}").status_code == 503
    assert str(room.pk) not in _listed(actors["member"])


@pytest.mark.django_db
def test_one_access_call_per_page(actors):
    for key in ("1", "2", "3"):
        _restricted_room(actors, key=key)
    Policies.calls.clear()
    _listed(actors["staff"])
    keys_per_call = [sorted(c["keys"]) for c in Policies.calls]
    assert all(k == ["1", "2", "3"] for k in keys_per_call)


# ── writing ──────────────────────────────────────────────────────────────


@pytest.mark.django_db
def test_write_capability_lets_readers_read_and_holders_post(actors):
    room = _restricted_room(actors, write_capability=WRITE_CAP)
    r = _client(actors["author"]).post(
        f"{URL}/{room.pk}/messages", {"body": "may I?"}, format="json"
    )
    assert r.status_code == 403
    assert _err(r) == "error.403.chat_write_forbidden"
    assert _client(actors["author"]).get(f"{URL}/{room.pk}").json()["can_post"] is False
    AccessScope.caps.add((str(actors["author"].pk), WRITE_CAP))
    r = _client(actors["author"]).post(
        f"{URL}/{room.pk}/messages", {"body": "now I may"}, format="json"
    )
    assert r.status_code == 201


@pytest.mark.django_db
def test_the_service_refuses_a_post_from_any_door(actors):
    room = _notes_room(actors)
    with pytest.raises(services.NotScopeMember) as exc:
        services.post_message(conversation=room, sender=actors["author"], body="x")
    assert exc.value.restricted is True
    # A system line has no sender to check and is the host's statement.
    services.post_message(conversation=room, sender=None, kind="system", body="m")


# ── fan-out ──────────────────────────────────────────────────────────────


@pytest.mark.django_db(transaction=True)
def test_inbox_fanout_reaches_readers_only(actors, monkeypatch):
    seen = []
    monkeypatch.setattr(
        realtime, "broadcast_message",
        lambda msg, conv, participant_ids=(): seen.append(set(participant_ids)),
    )
    room = _restricted_room(actors)
    # A row the member held from before the policy (or minted by any path)
    # must not route the room's messages to their inbox.
    from stapel_chat.models import ConversationParticipant

    for name in ("staff", "member", "outsider"):
        ConversationParticipant.objects.get_or_create(conversation=room, user=actors[name])
    services.post_message(conversation=room, sender=actors["author"], body="hello")
    assert seen[-1] == {str(actors["author"].pk), str(actors["staff"].pk)}


@pytest.mark.django_db(transaction=True)
def test_a_scope_room_no_longer_fans_out_to_a_former_member(actors, monkeypatch):
    seen = []
    monkeypatch.setattr(
        realtime, "broadcast_message",
        lambda msg, conv, participant_ids=(): seen.append(set(participant_ids)),
    )
    room = services.create_room(scope_key=SCOPE, title="General", creator=actors["author"])
    from stapel_chat.models import ConversationParticipant

    ConversationParticipant.objects.create(conversation=room, user=actors["outsider"])
    services.post_message(conversation=room, sender=actors["author"], body="hi")
    assert str(actors["outsider"].pk) not in seen[-1]
    assert str(actors["author"].pk) in seen[-1]


# ── access loss ──────────────────────────────────────────────────────────


@pytest.mark.django_db
def test_a_policy_flip_takes_effect_at_the_next_read_without_a_migration(actors):
    room = _restricted_room(actors)
    assert _client(actors["member"]).get(f"{URL}/{room.pk}").status_code == 404
    Policies.table["7"] = {"mode": "scope"}
    assert _client(actors["member"]).get(f"{URL}/{room.pk}").status_code == 200
    Policies.table["7"] = {"mode": "restricted", "participants": []}
    assert _client(actors["author"]).get(f"{URL}/{room.pk}").status_code == 404


@pytest.mark.django_db
def test_refresh_kicks_exactly_who_lost_access(actors, monkeypatch):
    kicked = []
    monkeypatch.setattr(
        realtime, "revoke_participant",
        lambda conv_id, user_id, reason=None: kicked.append((str(user_id), reason)),
    )
    room = _restricted_room(actors)
    services.room_participant(room, actors["staff"])
    AccessScope.caps.clear()
    from stapel_chat.functions import refresh_room_access

    out = refresh_room_access(
        {"scope_key": SCOPE, "subject_type": "request", "subject_key": "7"}
    )
    assert out == {"conversation_id": str(room.pk), "revoked": [str(actors["staff"].pk)]}
    assert kicked == [(str(actors["staff"].pk), "access_revoked")]
    assert refresh_room_access(
        {"scope_key": SCOPE, "subject_type": "request", "subject_key": "nope"}
    ) == {"conversation_id": None, "revoked": []}


@pytest.mark.django_db
def test_socket_gate_follows_the_policy(actors):
    room = _restricted_room(actors)
    assert _is_participant(room.pk, actors["author"].pk) is True
    assert _is_participant(room.pk, actors["staff"].pk) is True
    assert _is_participant(room.pk, actors["member"].pk) is False
    Policies.fail = True
    with pytest.raises(access.AccessUnavailable):
        _is_participant(room.pk, actors["staff"].pk)


async def _open(conv_id, user):
    comm = WebsocketCommunicator(ChatConsumer.as_asgi(), f"/ws/chat/{conv_id}")
    comm.scope["url_route"] = {"kwargs": {"conversation_id": str(conv_id)}}
    comm.scope["user"] = user
    connected, code = await comm.connect()
    return StreamClient(comm, connected=connected, close_code=code)


async def _next_non_presence(sock, timeout=3):
    while True:
        frame = await sock.receive(timeout=timeout)
        if frame.type != realtime.SIGNAL_PRESENCE:
            return frame


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_a_socket_outside_the_policy_is_refused_at_the_door(actors):
    room = await database_sync_to_async(_restricted_room)(actors)
    sock = await _open(room.pk, actors["member"])
    assert not sock.connected
    assert sock.close_code == CLOSE_FORBIDDEN


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_a_live_socket_loses_the_stream_within_the_reauthorize_interval(actors):
    """No refresh call, no revoke: the substrate's periodic re-check asks the
    policy again and closes 4403 — the bound is AUTHORIZE_CACHE_S."""
    room = await database_sync_to_async(_restricted_room)(actors)
    with override_settings(
        STAPEL_REALTIME={"AUTHORIZE_CACHE_S": 0.3, "ALLOWED_ORIGINS": []}
    ):
        sock = await _open(room.pk, actors["staff"])
        assert sock.connected
        AccessScope.caps.clear()
        err = await _next_non_presence(sock, timeout=3)
        assert err.type == wire.ERROR
        assert err.payload["code"] == wire.ERROR_UNAUTHORIZED
        assert await sock.wait_closed(timeout=3) == CLOSE_FORBIDDEN


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_refresh_closes_the_live_socket_at_once(actors):
    room = await database_sync_to_async(_restricted_room)(actors)
    with override_settings(
        STAPEL_REALTIME={"AUTHORIZE_CACHE_S": 300, "ALLOWED_ORIGINS": []}
    ):
        sock = await _open(room.pk, actors["author"])
        assert sock.connected
        Policies.table["7"] = {"mode": "staff", "read_capability": READ_CAP}
        await database_sync_to_async(services.refresh_room_access)(
            scope_key=SCOPE, subject_type="request", subject_key="7"
        )
        kick = await _next_non_presence(sock)
        assert kick.type == wire.KICK
        assert kick.payload["reason"] == "access_revoked"
        assert await sock.wait_closed(timeout=3) == CLOSE_REVOKED


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_a_socket_send_without_the_write_capability_is_refused(actors):
    room = await database_sync_to_async(_restricted_room)(
        actors, write_capability=WRITE_CAP
    )
    with override_settings(
        STAPEL_REALTIME={"AUTHORIZE_CACHE_S": 300, "ALLOWED_ORIGINS": []}
    ):
        sock = await _open(room.pk, actors["author"])
        assert sock.connected
        await sock.send("send", {"body": "no", "client_msg_id": "w-1"})
        err = await _next_non_presence(sock)
        assert err.type == wire.ERROR
        assert err.payload["code"] == "write_forbidden"
        assert err.payload["client_msg_id"] == "w-1"
        await sock.communicator.disconnect()
    assert not await database_sync_to_async(
        Message.objects.filter(conversation=room, body="no").exists
    )()


# ── registration ─────────────────────────────────────────────────────────


def test_an_invalid_static_policy_is_refused_at_registration():
    with pytest.raises(InvalidSubjectPolicy):
        register_subject_type(
            "broken", {"card_function": "x.cards", "access": {"mode": "staff"}}
        )


def test_policy_parsing():
    assert access.parse_policy(None) is access.OPEN
    p = access.parse_policy({"mode": "restricted", "participants": [1, "2", ""]})
    assert p.participants == frozenset({"1", "2"})
    with pytest.raises(access.InvalidAccessPolicy):
        access.parse_policy({"mode": "everyone"})
    # Participants mean nothing outside restricted mode.
    assert access.parse_policy(
        {"mode": "staff", "read_capability": "c", "participants": ["1"]}
    ).participants == frozenset()


# ── a type that is not registered any more ───────────────────────────────


@pytest.mark.django_db
@pytest.mark.parametrize("restricted", [False, True])
def test_a_room_of_an_unregistered_type_is_closed_to_every_reader(
    settings, api_client, user, other_user, capsys, restricted
):
    """Its policy is gone, so nobody can say whom it was kept from."""
    from django.core.management import call_command

    from .space import URL, as_user

    policy = {"label": "Memo"}
    if restricted:
        policy["access"] = {"mode": "restricted", "participants": [str(user.pk)]}
    settings.STAPEL_CHAT = {"SUBJECT_TYPES": {"memo": policy}}
    room, _made = services.open_subject_room(
        scope_key="", subject_type="memo", subject_key="1", title="t", creator=user
    )
    plain = services.create_room(scope_key="", creator=user)
    services.post_message(conversation=room, sender=user, body="zebra")
    settings.STAPEL_CHAT = {"SUBJECT_TYPES": {}}
    where = f"{URL}/{room.pk}"
    for reader in (user, other_user):
        client = as_user(api_client, reader)
        for path in (where, f"{where}/messages"):
            answer = client.get(path)
            assert answer.status_code == 404
            assert answer.json()["localizable_error"] == (
                "error.404.chat_conversation_not_found"
            )
        assert str(room.pk) not in client.get(URL).content.decode()
        assert client.get(f"{URL}/{plain.pk}").status_code == 200
    services.post_system_message(room.pk, "chat.call.ended")
    assert Message.objects.filter(conversation=room).count() == 2
    call_command("chat_audit_workspace_boundary", "--verbose")
    out = capsys.readouterr().out
    assert "not registered, closed to every reader: 1 of 2" in out
    assert f"{room.pk} memo" in out
    settings.STAPEL_CHAT = {"SUBJECT_TYPES": {"memo": policy}}
    assert as_user(api_client, user).get(f"{where}/messages").status_code == 200
