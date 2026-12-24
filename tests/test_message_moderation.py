"""Message moderation: hide (keeping the original), unhide, move, verdicts.

The leak tests walk every path a message body leaves the server and assert
that a hidden body leaves only towards its author and the scope's moderators.
"""
import pytest
from channels.db import database_sync_to_async
from django.test import override_settings
from stapel_core.comm import action_registry, subscribe_action
from stapel_realtime import envelope as wire

from stapel_chat import realtime, services
from stapel_chat.models import Message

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

actors = _access.actors
access_scope = _access.access_scope

SECRET = "the original words"


class ModScope(AccessScope):
    moderators: set = set()

    def can_moderate(self, user, scope_key):
        return scope_key == SCOPE and str(user.pk) in self.moderators


@pytest.fixture(autouse=True)
def mod_scope(settings, actors, access_scope):
    settings.STAPEL_CHAT = {"SCOPE_PROVIDER": "tests.test_message_moderation.ModScope"}
    ModScope.members = {str(actors[n].pk) for n in ("author", "staff", "member")}
    ModScope.caps = set()
    ModScope.moderators = {str(actors["staff"].pk)}
    yield


def _room(actors, title="General"):
    return services.create_room(scope_key=SCOPE, title=title, creator=actors["staff"])


def _hidden(actors, room=None, **kw):
    room = room or _room(actors)
    msg = services.post_message(
        conversation=room, sender=actors["author"], body=SECRET,
        attachments=[{"key": f"file/{'ab' * 32}", "type": "file"}], **kw,
    )
    services.hide_message(message=msg, actor=actors["staff"], reason="rude")
    msg.refresh_from_db()
    return room, msg


def _history(user, room):
    r = _client(user).get(f"{URL}/{room.pk}/messages")
    assert r.status_code == 200
    return {m["id"]: m for m in r.json()["items"]}


# ── REST: per viewer ─────────────────────────────────────────────────────


@pytest.mark.django_db
def test_history_redacts_for_readers_and_reveals_to_author_and_moderator(actors):
    room, msg = _hidden(actors)
    member = _history(actors["member"], room)[str(msg.pk)]
    assert member["hidden"] is True and member["deleted"] is False
    assert member["body"] == "" and member["attachments"] == []
    assert member["hidden_by"] == "" and member["hide_reason"] == ""
    author = _history(actors["author"], room)[str(msg.pk)]
    assert author["body"] == SECRET and len(author["attachments"]) == 1
    assert author["hidden_by"] == "" and author["hide_reason"] == ""
    mod = _history(actors["staff"], room)[str(msg.pk)]
    assert mod["body"] == SECRET
    assert mod["hidden_by"] == str(actors["staff"].pk) and mod["hide_reason"] == "rude"


@pytest.mark.django_db
def test_the_attachment_door_is_closed_to_other_readers(actors):
    room, msg = _hidden(actors)
    r = _client(actors["member"]).get(f"{URL}/{room.pk}/messages/{msg.pk}/attachments/0")
    assert r.status_code == 404
    assert r.json()["localizable_error"] == "error.404.chat_attachment_not_found"
    # The author passes the hidden gate: whatever answers next is the CDN's.
    assert services.may_read_hidden(msg, actors["author"]) is True
    assert services.may_read_hidden(msg, actors["staff"]) is True
    assert services.may_read_hidden(msg, actors["member"]) is False


@pytest.mark.django_db
def test_inbox_line_search_and_unread_never_carry_it(actors):
    room, msg = _hidden(actors)
    for name in ("member", "author", "staff"):
        row = _listed(actors[name])[str(room.pk)]
        assert row["last_message"]["body_preview"] is None
        assert row["last_message"]["preview_reason"] == "hidden"
        assert row["last_message"]["attachment_count"] == 0
        assert str(room.pk) not in _listed(actors[name], search="original words")
    assert _listed(actors["member"])[str(room.pk)]["unread_count"] == 0
    assert str(room.pk) not in _listed(actors["member"], unread="true")
    r = _client(actors["member"]).get(f"{URL}/{room.pk}")
    assert r.json()["last_message"]["body_preview"] is None


@pytest.mark.django_db
def test_wire_payload_and_replay_rows_are_redacted(actors):
    room, msg = _hidden(actors)
    payload = realtime.message_payload(msg, room)
    assert payload["hidden"] is True
    assert payload["body"] == "" and payload["attachments"] == []
    rows = services.journal_rows(conversation_id=room.pk, after_seq=0, limit=50)
    hidden_row = next(r for r in rows if r.pk == msg.pk)
    assert realtime.message_payload(hidden_row, room)["body"] == ""


@pytest.mark.django_db
def test_events_carry_no_body(actors):
    seen = []
    for name in ("chat.message.hidden", "chat.message.unhidden"):
        subscribe_action(name, seen.append)
    try:
        room, msg = _hidden(actors)
        services.unhide_message(message=msg, actor=actors["staff"])
    finally:
        for name in ("chat.message.hidden", "chat.message.unhidden"):
            action_registry._subscribers[name].remove(seen.append)
    assert [e.event_type for e in seen] == ["chat.message.hidden", "chat.message.unhidden"]
    for e in seen:
        assert SECRET not in str(e.payload)
    assert "rude" not in str(seen[0].payload), "the note is for the moderators"
    assert seen[0].payload["source"] == "moderator"


@pytest.mark.django_db
def test_moderation_content_serves_the_original_to_the_moderation_module(actors):
    room, msg = _hidden(actors)
    out = services.moderation_content(str(msg.pk))
    assert out["text"] == SECRET and out["hidden"] is True


@pytest.mark.django_db
def test_unhide_restores_everywhere_and_takes_a_fresh_rev_seq(actors):
    room, msg = _hidden(actors)
    rev = msg.rev_seq
    services.unhide_message(message=msg, actor=actors["staff"])
    msg.refresh_from_db()
    assert msg.rev_seq > rev
    assert _history(actors["member"], room)[str(msg.pk)]["body"] == SECRET
    assert _listed(actors["member"])[str(room.pk)]["last_message"]["body_preview"] == SECRET


@pytest.mark.django_db
def test_the_author_cannot_edit_a_hidden_message(actors):
    room, msg = _hidden(actors)
    r = _client(actors["author"]).patch(
        f"{URL}/{room.pk}/messages/{msg.pk}", {"body": "sanitised"}, format="json"
    )
    assert r.status_code == 403
    assert r.json()["localizable_error"] == "error.403.chat_message_hidden"


# ── REST: the moderator's doors ──────────────────────────────────────────


@pytest.mark.django_db
def test_only_moderators_hide_and_unhide(actors):
    room = _room(actors)
    msg = services.post_message(conversation=room, sender=actors["author"], body=SECRET)
    base = f"{URL}/{room.pk}/messages/{msg.pk}"
    r = _client(actors["member"]).post(f"{base}/hide", {"reason": "x"}, format="json")
    assert r.status_code == 403
    assert r.json()["localizable_error"] == "error.403.chat_not_moderator"
    r = _client(actors["staff"]).post(f"{base}/hide", {"reason": "spam"}, format="json")
    assert r.status_code == 200
    assert r.json()["hidden"] is True and r.json()["body"] == SECRET
    assert r.json()["hide_reason"] == "spam"
    r = _client(actors["staff"]).post(f"{base}/hide", {}, format="json")  # idempotent
    assert r.status_code == 200 and r.json()["hide_reason"] == "spam"
    r = _client(actors["staff"]).post(f"{base}/unhide")
    assert r.status_code == 200 and r.json()["hidden"] is False


@pytest.mark.django_db
def test_a_moderator_outside_a_restricted_room_cannot_reach_it(actors):
    room = _access._notes_room(actors)
    msg = services.post_message(conversation=room, sender=None, kind="system", body="m")
    r = _client(actors["staff"]).post(f"{URL}/{room.pk}/messages/{msg.pk}/hide")
    assert r.status_code == 404


# ── move ─────────────────────────────────────────────────────────────────


@pytest.mark.django_db
def test_move_copies_and_tombstones_with_links_both_ways(actors):
    source = _room(actors, "General")
    target = _room(actors, "Roads")
    first = services.post_message(conversation=source, sender=actors["member"], body="q")
    msg = services.post_message(
        conversation=source, sender=actors["author"], body="pothole on 3rd", reply_to=first
    )
    reply = services.post_message(
        conversation=source, sender=actors["member"], body="+1", reply_to=msg
    )
    r = _client(actors["staff"]).post(
        f"{URL}/{source.pk}/messages/{msg.pk}/move",
        {"conversation_id": str(target.pk)}, format="json",
    )
    assert r.status_code == 201, r.content
    copy = r.json()
    assert copy["conversation_id"] == str(target.pk)
    assert copy["sender_id"] == str(actors["author"].pk)
    assert copy["body"] == "pothole on 3rd"
    assert copy["moved_from"] == str(msg.pk)
    assert copy["reply_to"] is None
    msg.refresh_from_db()
    assert Message.objects.get(pk=copy["id"]).created_at == msg.created_at
    assert msg.deleted_at is not None and msg.body == ""
    assert str(msg.moved_to_id) == copy["id"]
    old = _history(actors["member"], source)[str(msg.pk)]
    assert old["deleted"] is True and old["moved_to"] == copy["id"]
    reply.refresh_from_db()
    assert reply.reply_to_id == msg.pk


@pytest.mark.django_db
def test_move_refusals(actors):
    source = _room(actors, "General")
    other_scope = services.create_room(scope_key="ws-2", title="Elsewhere", creator=actors["staff"])
    closed = _room(actors, "Closed")
    services.update_room(conversation=closed, actor=actors["staff"], changes={"state": "closed"})
    msg = services.post_message(conversation=source, sender=actors["author"], body="x")
    for target in (other_scope, closed, source):
        with pytest.raises(services.MoveRefused):
            services.move_message(message=msg, target=target, actor=actors["staff"])
    r = _client(actors["member"]).post(
        f"{URL}/{source.pk}/messages/{msg.pk}/move",
        {"conversation_id": str(closed.pk)}, format="json",
    )
    assert r.status_code == 403
    r = _client(actors["staff"]).post(
        f"{URL}/{source.pk}/messages/{msg.pk}/move",
        {"conversation_id": str(closed.pk)}, format="json",
    )
    assert r.status_code == 400
    assert r.json()["localizable_error"] == "error.400.chat_move_refused"


# ── reports and verdicts ─────────────────────────────────────────────────


@pytest.mark.django_db
def test_only_a_reader_may_report_someone_elses_live_message(actors):
    room = _access._restricted_room(actors)
    ModScope.caps = {(str(actors["staff"].pk), _access.READ_CAP)}
    msg = services.post_message(conversation=room, sender=actors["author"], body="hi")
    staff_msg = services.post_message(conversation=room, sender=actors["staff"], body="ok")
    can = services.can_report_message
    assert can(reporter_id=actors["author"].pk, message_key=str(staff_msg.pk)) is True
    assert can(reporter_id=actors["author"].pk, message_key=str(msg.pk)) is False  # own
    assert can(reporter_id=actors["member"].pk, message_key=str(staff_msg.pk)) is False
    assert can(reporter_id=None, message_key=str(staff_msg.pk)) is False
    assert can(reporter_id=actors["author"].pk, message_key=f"{room.pk}:{staff_msg.pk}") is True
    assert can(reporter_id=actors["author"].pk, message_key="not-a-uuid") is False


@pytest.mark.django_db
def test_verdicts_hide_and_lift_only_their_own_hide(actors):
    room = _room(actors)
    msg = services.post_message(conversation=room, sender=actors["author"], body="buy now")
    assert services.apply_verdict(target_key=str(msg.pk), decision="needs_review") == "noop"
    assert services.apply_verdict(
        target_key=str(msg.pk), decision="rejected", reason_code="spam"
    ) == "hidden"
    msg.refresh_from_db()
    assert msg.hide_source == "verdict" and msg.hide_reason == "spam" and msg.hidden_by is None
    assert services.apply_verdict(target_key=str(msg.pk), decision="approved") == "unhidden"
    services.hide_message(message=msg, actor=actors["staff"], reason="mine")
    assert services.apply_verdict(target_key=str(msg.pk), decision="approved") == "noop"
    msg.refresh_from_db()
    assert msg.hidden_at is not None
    assert services.apply_verdict(target_key="nope", decision="rejected") == "missing"


@pytest.mark.django_db
def test_the_verdict_event_handler_acts_on_chat_targets_only(actors):
    from types import SimpleNamespace

    from stapel_chat.actions import handle_moderation_completed

    room = _room(actors)
    msg = services.post_message(conversation=room, sender=actors["author"], body="x")
    handle_moderation_completed(SimpleNamespace(payload={
        "target_type": "post", "target_key": str(msg.pk), "decision": "rejected",
    }))
    msg.refresh_from_db()
    assert msg.hidden_at is None
    handle_moderation_completed(SimpleNamespace(payload={
        "target_type": "chat_message", "target_key": str(msg.pk),
        "decision": "rejected", "reason_code": "offensive",
    }))
    msg.refresh_from_db()
    assert msg.hidden_at is not None and msg.hide_reason == "offensive"


# ── the socket ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_hide_reaches_open_sockets_as_a_redacted_frame_and_replays_redacted(actors):
    room = await database_sync_to_async(_room)(actors)
    msg = await database_sync_to_async(services.post_message)(
        conversation=room, sender=actors["author"], body=SECRET
    )
    with override_settings(STAPEL_REALTIME={"AUTHORIZE_CACHE_S": 300, "ALLOWED_ORIGINS": []}):
        sock = await _open(room.pk, actors["member"])
        assert sock.connected
        await _subscribed(sock)
        await database_sync_to_async(services.hide_message)(
            message=msg, actor=actors["staff"], reason="rude"
        )
        frame = await _next_non_presence(sock)
        assert frame.type == wire.LIVE
        assert frame.payload["message_id"] == str(msg.pk)
        assert frame.payload["hidden"] is True and frame.payload["body"] == ""
        await sock.communicator.disconnect()

        # A client that was offline replays the row redacted, even the author.
        late = await _open(room.pk, actors["author"])
        await late.send(wire.HELLO, {"last_seq": 0})
        bodies = []
        while True:
            f = await _next_non_presence(late)
            if f.type == wire.REPLAY and f.payload["message_id"] == str(msg.pk):
                bodies.append(f.payload["body"])
            if f.type == wire.REPLAY_DONE:
                break
        assert bodies == [""]
        await late.communicator.disconnect()


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_a_socket_edit_of_a_hidden_message_is_refused(actors):
    room = await database_sync_to_async(_room)(actors)
    msg = await database_sync_to_async(services.post_message)(
        conversation=room, sender=actors["author"], body=SECRET
    )
    await database_sync_to_async(services.hide_message)(message=msg, actor=actors["staff"])
    with override_settings(STAPEL_REALTIME={"AUTHORIZE_CACHE_S": 300, "ALLOWED_ORIGINS": []}):
        sock = await _open(room.pk, actors["author"])
        await sock.send("edit", {"message_id": str(msg.pk), "body": "clean"})
        err = await _next_non_presence(sock)
        while err.type != wire.ERROR:
            err = await _next_non_presence(sock)
        assert err.payload["code"] == "hidden"
        await sock.communicator.disconnect()
