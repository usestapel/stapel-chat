"""Room topics: description, open/closed, hidden, pinned — over REST and live."""
import pytest
from channels.db import database_sync_to_async
from django.test import override_settings
from stapel_realtime import envelope as wire

from stapel_chat import realtime, services
from stapel_chat.models import Message, MessageKind

from . import test_room_access as _access
from .test_realtime import _subscribed
from .test_room_access import (
    SCOPE,
    URL,
    AccessScope,
    _client,
    _listed,
    _next_non_presence,
    _open,
)

# The access module's fixtures, shared by name.
actors = _access.actors
access_scope = _access.access_scope


class TopicScope(AccessScope):
    """Members as AccessScope; `creators` may create, `managers` may update."""

    creators: set = set()
    managers: set = set()

    def can_manage_rooms(self, request, scope_key):
        return str(request.user.pk) in self.creators

    def can_update_rooms(self, request, scope_key):
        return str(request.user.pk) in self.managers


@pytest.fixture(autouse=True)
def topic_scope(settings, actors, access_scope):
    settings.STAPEL_CHAT = {"SCOPE_PROVIDER": "tests.test_room_topics.TopicScope"}
    TopicScope.members = {str(actors[n].pk) for n in ("author", "staff", "member")}
    TopicScope.caps = set()
    TopicScope.creators = {str(actors["staff"].pk), str(actors["author"].pk)}
    TopicScope.managers = {str(actors["staff"].pk)}
    yield


def _room(actors, **kw):
    return services.create_room(
        scope_key=SCOPE, title="Roads", creator=actors["staff"], **kw
    )


def _direct(actors):
    return services.create_direct(
        owner=actors["staff"], other_user_id=actors["member"].pk, scope_key=SCOPE
    )


def _patch(user, room, **data):
    return _client(user).patch(f"{URL}/{room.pk}", data, format="json")


@pytest.mark.django_db
def test_create_carries_a_description(actors):
    r = _client(actors["staff"]).post(
        URL,
        {"kind": "group", "membership": "scope", "title": "Roads",
         "description": "Potholes and lighting"},
        format="json",
    )
    assert r.status_code == 201
    body = r.json()
    assert body["description"] == "Potholes and lighting"
    assert body["state"] == "open" and body["hidden"] is False and body["pinned"] is False


@pytest.mark.django_db
def test_patch_renders_the_card_for_its_reader(actors):
    """PATCH answers with the room's card; a card_scoped type is asked for the
    manager who sent it. Fails if the view drops ``viewer=request.user``."""
    from stapel_core.comm import function, function_registry

    from stapel_chat.subjects import register_subject_type, reset_subject_types

    calls = []

    @function("posts.subject_cards")
    def _cards(payload):
        calls.append(dict(payload))
        return {"cards": {k: {"id": k, "gone": False} for k in payload["keys"]}}

    register_subject_type(
        "post", {"card_function": "posts.subject_cards", "card_scoped": True}
    )
    try:
        room = _room(actors, subject_type="post", subject_key="p1")
        r = _patch(actors["staff"], room, title="Lights")
        assert r.status_code == 200, r.content
        assert calls == [
            {"keys": ["p1"], "scope_key": SCOPE, "viewer_id": str(actors["staff"].pk)}
        ]
    finally:
        reset_subject_types()
        function_registry._providers.pop("posts.subject_cards", None)


@pytest.mark.django_db
def test_creating_and_managing_are_distinct_authorities(actors):
    room = _room(actors)
    # The author may create topics but not manage them in this deployment.
    r = _patch(actors["author"], room, title="Mine now")
    assert r.status_code == 403
    assert r.json()["localizable_error"] == "error.403.chat_rooms_forbidden"
    r = _patch(actors["staff"], room, title="Roads and lighting", description="Repairs")
    assert r.status_code == 200
    assert r.json()["title"] == "Roads and lighting"
    assert r.json()["description"] == "Repairs"


@pytest.mark.django_db
def test_a_non_reader_cannot_learn_the_room_exists_through_patch(actors):
    room = _room(actors)
    TopicScope.managers.add(str(actors["outsider"].pk))
    r = _patch(actors["outsider"], room, title="x")
    assert r.status_code == 403
    assert r.json()["localizable_error"] == "error.403.chat_not_participant"


@pytest.mark.django_db
def test_patch_refuses_an_explicit_thread(actors):
    conv = _direct(actors)
    r = _patch(actors["staff"], conv, title="x")
    assert r.status_code == 400
    assert r.json()["localizable_error"] == "error.400.chat_not_a_room"


@pytest.mark.django_db
def test_closed_is_read_only_for_everyone_including_the_manager(actors):
    room = _room(actors)
    mine = services.post_message(conversation=room, sender=actors["staff"], body="before")
    assert _patch(actors["staff"], room, state="closed").json()["can_post"] is False
    for user in (actors["staff"], actors["member"]):
        r = _client(user).post(f"{URL}/{room.pk}/messages", {"body": "x"}, format="json")
        assert r.status_code == 403
        assert r.json()["localizable_error"] == "error.403.chat_room_closed"
    r = _client(actors["staff"]).patch(
        f"{URL}/{room.pk}/messages/{mine.pk}", {"body": "changed"}, format="json"
    )
    assert r.json()["localizable_error"] == "error.403.chat_room_closed"
    r = _client(actors["staff"]).delete(f"{URL}/{room.pk}/messages/{mine.pk}")
    assert r.json()["localizable_error"] == "error.403.chat_room_closed"
    # Still readable.
    r = _client(actors["member"]).get(f"{URL}/{room.pk}/messages")
    assert r.status_code == 200
    # Reopen, and posting works again.
    _patch(actors["staff"], room, state="open")
    r = _client(actors["member"]).post(f"{URL}/{room.pk}/messages", {"body": "x"}, format="json")
    assert r.status_code == 201


@pytest.mark.django_db
def test_close_and_reopen_leave_system_lines_with_the_actor(actors):
    room = _room(actors)
    _patch(actors["staff"], room, state="closed")
    _patch(actors["staff"], room, state="closed")  # idempotent: no second line
    _patch(actors["staff"], room, state="open")
    lines = list(
        Message.objects.filter(conversation=room, kind=MessageKind.SYSTEM)
        .order_by("seq").values_list("body", flat=True)
    )
    pk = actors["staff"].pk
    assert lines == [f"chat.room.closed:{pk}", f"chat.room.reopened:{pk}"]


@pytest.mark.django_db
def test_invalid_state_is_a_400(actors):
    r = _patch(actors["staff"], _room(actors), state="archived")
    assert r.status_code == 400


@pytest.mark.django_db
def test_hidden_rooms_leave_the_default_list_and_stay_readable(actors):
    room = _room(actors)
    other = services.create_room(scope_key=SCOPE, title="General", creator=actors["staff"])
    _patch(actors["staff"], room, hidden=True)
    listed = _listed(actors["member"])
    assert str(room.pk) not in listed and str(other.pk) in listed
    hidden = _listed(actors["member"], hidden="true")
    assert set(hidden) == {str(room.pk)} and hidden[str(room.pk)]["hidden"] is True
    assert _client(actors["member"]).get(f"{URL}/{room.pk}").status_code == 200
    _patch(actors["staff"], room, hidden=False)
    assert str(room.pk) in _listed(actors["member"])


@pytest.mark.django_db
def test_pinned_and_subject_filters(actors):
    general = services.create_room(scope_key=SCOPE, title="General", creator=actors["staff"])
    topic = _room(actors)
    subject_room, _ = services.open_subject_room(
        scope_key=SCOPE, subject_type="post", subject_key="1"
    )
    dm = _direct(actors)
    _patch(actors["staff"], general, pinned=True)
    assert set(_listed(actors["staff"], pinned="true")) == {str(general.pk)}
    assert str(general.pk) not in _listed(actors["staff"], pinned="false")
    rooms = set(_listed(actors["staff"], membership="scope"))
    assert {str(general.pk), str(topic.pk), str(subject_room.pk)} <= rooms
    assert str(dm.pk) not in rooms
    assert str(subject_room.pk) not in _listed(actors["staff"], membership="scope", subject="none")
    assert set(_listed(actors["staff"], subject_type="post")) == {str(subject_room.pk)}
    assert str(general.pk) in _listed(actors["staff"], pinned="bogus")


@pytest.mark.django_db
def test_rename_does_not_reorder_the_inbox(actors):
    room = _room(actors)
    room.refresh_from_db()
    before = room.updated_at
    _patch(actors["staff"], room, title="Renamed")
    room.refresh_from_db()
    assert room.updated_at == before


@pytest.mark.django_db
def test_the_audit_event_carries_before_and_after(actors):
    from stapel_core.comm import action_registry, subscribe_action

    seen = []
    subscribe_action("chat.conversation.updated", seen.append)
    try:
        _audit(actors)
    finally:
        action_registry._subscribers["chat.conversation.updated"].remove(seen.append)
    assert len(seen) == 1
    payload = seen[0].payload
    assert payload["changed"] == {"state": ["open", "closed"], "title": ["Roads", "Lights"]}
    assert payload["actor_id"] == str(actors["staff"].pk)
    assert payload["room"]["state"] == "closed"


def _audit(actors):
    room = _room(actors)
    _patch(actors["staff"], room, title="Lights", state="closed")
    _patch(actors["staff"], room, title="Lights")  # nothing changed: no event


@pytest.mark.django_db(transaction=True)
def test_room_updated_reaches_readers_only(actors, monkeypatch):
    seen = []
    monkeypatch.setattr(
        realtime, "broadcast_room_updated",
        lambda conv, changed, participant_ids=(): seen.append(
            (list(changed), set(participant_ids))
        ),
    )
    from stapel_chat.models import ConversationParticipant

    room = _room(actors)
    ConversationParticipant.objects.create(conversation=room, user=actors["member"])
    ConversationParticipant.objects.create(conversation=room, user=actors["outsider"])
    _patch(actors["staff"], room, description="Repairs")
    assert seen == [(
        ["description"], {str(actors["staff"].pk), str(actors["member"].pk)}
    )]


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_live_rename_and_close_on_the_open_socket(actors):
    room = await database_sync_to_async(_room)(actors)
    with override_settings(STAPEL_REALTIME={"AUTHORIZE_CACHE_S": 300, "ALLOWED_ORIGINS": []}):
        sock = await _open(room.pk, actors["member"])
        assert sock.connected
        await _subscribed(sock)
        await database_sync_to_async(services.update_room)(
            conversation=room, actor=actors["staff"],
            changes={"title": "Lights", "state": "closed"},
        )
        frames = []
        while len(frames) < 2:
            frames.append(await _next_non_presence(sock))
        updated = next(f for f in frames if f.type == realtime.SIGNAL_ROOM_UPDATED)
        assert updated.payload["title"] == "Lights"
        assert updated.payload["state"] == "closed"
        assert sorted(updated.payload["changed"]) == ["state", "title"]
        # the system line arrives as a durable frame
        assert any(f.type == wire.LIVE and f.payload["kind"] == "system" for f in frames) or (
            (await _next_non_presence(sock)).type == wire.LIVE
        )
        await sock.send("send", {"body": "late", "client_msg_id": "c-9"})
        err = await _next_non_presence(sock)
        while err.type != wire.ERROR:
            err = await _next_non_presence(sock)
        assert err.payload["code"] == "room_closed"
        assert err.payload["client_msg_id"] == "c-9"
        await sock.communicator.disconnect()
