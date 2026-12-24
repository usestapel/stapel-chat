"""``reply_preview``, the read of one message by id, and the centred window.

A reply quotes its original by id; ``reply_preview`` is what the quote draws,
read from the original at every read. The tests below cover every kind of
original, every state it can reach after the reply was written, the equality
of REST, the socket and ``chat.message_for_user``, who sees what, the query
budget of a history page, ``GET …/messages/{id}`` under the history's own
access rules, and ``anchor=<seq>&direction=center`` around a message.
"""
import pytest
from channels.db import database_sync_to_async
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from stapel_core.comm import action_registry, subscribe_action
from stapel_realtime import envelope as wire

from stapel_chat import consumers, realtime, services
from stapel_chat.models import Message

from . import test_message_moderation as _mod
from . import test_room_access as _access
from .test_realtime import _subscribed
from .test_room_access import SCOPE, URL, _client, _next_non_presence, _open

actors = _access.actors
access_scope = _access.access_scope
mod_scope = _mod.mod_scope

SECRET = "the original words"
PREVIEW_B64 = "data:image/webp;base64,UklGRg=="


def _image(n=1):
    return {
        "key": f"image/{('%02d' % n) * 32}",
        "type": "image",
        "width": 1200,
        "height": 800,
        "aspect": 1.5,
        "preview_b64": PREVIEW_B64,
    }


def _video():
    return {
        "key": f"video/{'cd' * 32}",
        "type": "video",
        "aspect": 1.7777,
        "duration_ms": 4200,
        "preview_b64": PREVIEW_B64,
    }


AUDIO = {"key": f"audio/{'ef' * 32}", "type": "audio", "duration_ms": 3100}
FILE = {"key": f"file/{'ab' * 32}", "type": "file", "name": "contract.pdf"}
POINT = {"type": "location", "lat": 52.37, "lon": 4.89, "title": "Dam Square"}


def _room(actors, title="General"):
    return services.create_room(scope_key=SCOPE, title=title, creator=actors["staff"])


def _say(room, user, body="", attachments=(), reply_to=None):
    return services.post_message(
        conversation=room, sender=user, body=body,
        attachments=list(attachments), reply_to=reply_to,
    )


def _history(user, room, **params):
    r = _client(user).get(f"{URL}/{room.pk}/messages", params)
    assert r.status_code == 200, r.content
    return {m["id"]: m for m in r.json()["items"]}


def _quote(user, room, reply):
    return _history(user, room)[str(reply.pk)]["reply_preview"]


def _get(user, room, msg_id):
    return _client(user).get(f"{URL}/{room.pk}/messages/{msg_id}")


# ── every kind of original ──────────────────────────────────────────────


@pytest.mark.django_db
def test_a_text_original(actors):
    room = _room(actors)
    original = _say(room, actors["author"], "  Is the   bicycle\nstill there?  ")
    reply = _say(room, actors["member"], "yes", reply_to=original)
    quote = _quote(actors["member"], room, reply)
    assert quote == {
        "id": str(original.pk),
        "seq": original.seq,
        "kind": "text",
        "state": "live",
        "text": "Is the bicycle still there?",
        "sender_id": str(actors["author"].pk),
        "attachment_types": [],
        "attachment_count": 0,
        "thumbnail": None,
    }
    # reply_to is unchanged beside it.
    assert _history(actors["member"], room)[str(reply.pk)]["reply_to"] == str(original.pk)


@pytest.mark.django_db
def test_the_text_is_one_bounded_line(actors):
    room = _room(actors)
    original = _say(room, actors["author"], "word " * 200)
    quote = _quote(actors["member"], room, _say(room, actors["member"], "x", reply_to=original))
    assert len(quote["text"]) <= 140 and "\n" not in quote["text"]
    assert quote["text"].startswith("word word")


@pytest.mark.django_db
def test_a_single_picture_carries_a_thumbnail_in_the_attachment_shape(actors):
    room = _room(actors)
    original = _say(room, actors["author"], "", [_image()])
    quote = _quote(actors["member"], room, _say(room, actors["member"], "nice", reply_to=original))
    assert quote["text"] == ""
    assert quote["attachment_types"] == ["image"] and quote["attachment_count"] == 1
    thumb = quote["thumbnail"]
    assert thumb["type"] == "image" and thumb["key"] == _image()["key"]
    assert thumb["preview_b64"] == PREVIEW_B64 and thumb["aspect"] == 1.5
    assert thumb["preview_kind"] == "blur"
    assert thumb["href"].endswith(f"/messages/{original.pk}/attachments/0")
    # Reference form: no signed URL is issued through a quote.
    assert thumb["variants"] == [] and thumb["poster_url"] is None
    # Every AttachmentResponse key is present.
    full = _history(actors["member"], room)[str(original.pk)]["attachments"][0]
    assert set(thumb) == set(full)


@pytest.mark.django_db
def test_several_attachments_count_all_and_thumbnail_the_first_visual_one(actors):
    room = _room(actors)
    original = _say(room, actors["author"], "the papers", [FILE, _video(), _image(2), _image(3)])
    quote = _quote(actors["member"], room, _say(room, actors["member"], "ok", reply_to=original))
    assert quote["text"] == "the papers"
    assert quote["attachment_types"] == ["file", "video", "image"]
    assert quote["attachment_count"] == 4
    assert quote["thumbnail"]["type"] == "video"
    assert quote["thumbnail"]["preview_kind"] == "poster"
    assert quote["thumbnail"]["href"].endswith("/attachments/1")


@pytest.mark.django_db
def test_a_voice_note_and_a_file_have_no_thumbnail(actors):
    room = _room(actors)
    voice = _say(room, actors["author"], "", [AUDIO])
    doc = _say(room, actors["author"], "", [FILE])
    q_voice = _quote(actors["member"], room, _say(room, actors["member"], "a", reply_to=voice))
    q_doc = _quote(actors["member"], room, _say(room, actors["member"], "b", reply_to=doc))
    assert (q_voice["attachment_types"], q_voice["attachment_count"]) == (["audio"], 1)
    assert (q_doc["attachment_types"], q_doc["attachment_count"]) == (["file"], 1)
    assert q_voice["thumbnail"] is None and q_doc["thumbnail"] is None


@pytest.mark.django_db
def test_a_location_when_the_axis_is_on(actors, settings):
    settings.STAPEL_CHAT = {**settings.STAPEL_CHAT, "LOCATION_ATTACHMENTS": True}
    room = _room(actors)
    original = _say(room, actors["author"], "", [POINT])
    quote = _quote(actors["member"], room, _say(room, actors["member"], "omw", reply_to=original))
    assert quote["attachment_types"] == ["location"]
    assert quote["attachment_count"] == 1
    assert quote["thumbnail"] is None


@pytest.mark.django_db
def test_a_system_line_has_no_author_and_draws_only_a_labelled_marker(actors, settings):
    room = _room(actors)
    line = services.post_system_message(room.pk, "video.call.ended:188")
    reply = _say(room, actors["member"], "call me back", reply_to=line)
    quote = _quote(actors["member"], room, reply)
    assert quote["kind"] == "system" and quote["sender_id"] is None
    assert quote["text"] == ""
    settings.STAPEL_CHAT = {
        **settings.STAPEL_CHAT, "SYSTEM_LINE_LABELS": {"video.call.ended": "Call ended"},
    }
    assert _quote(actors["member"], room, reply)["text"] == "Call ended"


# ── the original changes after the reply ────────────────────────────────


def _assert_says_nothing(quote, original, state):
    assert quote["id"] == str(original.pk) and quote["seq"] == original.seq
    assert quote["state"] == state
    assert quote["text"] == ""
    assert quote["attachment_types"] == [] and quote["attachment_count"] == 0
    assert quote["thumbnail"] is None
    assert SECRET not in str(quote)


@pytest.mark.django_db
def test_a_quote_of_a_since_deleted_message_says_deleted(actors):
    room = _room(actors)
    original = _say(room, actors["author"], SECRET, [_image()])
    reply = _say(room, actors["member"], "quoting", reply_to=original)
    assert _quote(actors["member"], room, reply)["state"] == "live"
    services.delete_message(message=original, actor=actors["author"])
    for who in ("member", "author", "staff"):
        _assert_says_nothing(_quote(actors[who], room, reply), original, "deleted")
    assert _quote(actors["member"], room, reply)["sender_id"] == str(actors["author"].pk)


@pytest.mark.django_db
def test_a_quote_of_an_erased_author_says_deleted_with_no_author(actors):
    room = _room(actors)
    original = _say(room, actors["author"], SECRET)
    reply = _say(room, actors["member"], "quoting", reply_to=original)
    services.erase_user_messages(actors["author"].pk)
    quote = _quote(actors["member"], room, reply)
    _assert_says_nothing(quote, original, "deleted")


@pytest.mark.django_db
def test_a_quote_of_a_hidden_message_says_hidden_to_everyone(actors):
    """The quote follows the projection rule of the inbox line: hidden for
    every reader, the author and the moderator included. Both still read
    the original whole by its id."""
    room = _room(actors)
    original = _say(room, actors["author"], SECRET, [FILE])
    reply = _say(room, actors["member"], "quoting", reply_to=original)
    services.hide_message(message=original, actor=actors["staff"], reason="rude")
    for who in ("member", "author", "staff"):
        _assert_says_nothing(_quote(actors[who], room, reply), original, "hidden")
    assert _get(actors["staff"], room, original.pk).json()["body"] == SECRET
    assert _get(actors["author"], room, original.pk).json()["body"] == SECRET
    assert _get(actors["member"], room, original.pk).json()["body"] == ""
    services.unhide_message(message=original, actor=actors["staff"])
    assert _quote(actors["member"], room, reply)["text"] == SECRET


@pytest.mark.django_db
def test_a_quote_of_a_moved_message_says_moved(actors):
    room = _room(actors)
    target = _room(actors, title="Roads")
    original = _say(room, actors["author"], SECRET)
    reply = _say(room, actors["member"], "quoting", reply_to=original)
    services.move_message(message=original, target=target, actor=actors["staff"])
    _assert_says_nothing(_quote(actors["member"], room, reply), original, "moved")


@pytest.mark.django_db
def test_a_deleted_or_hidden_reply_quotes_nothing(actors):
    room = _room(actors)
    original = _say(room, actors["author"], "public words")
    gone = _say(room, actors["member"], "quoting", reply_to=original)
    hidden = _say(room, actors["member"], "quoting too", reply_to=original)
    services.delete_message(message=gone, actor=actors["member"])
    services.hide_message(message=hidden, actor=actors["staff"])
    history = _history(actors["author"], room)
    assert history[str(gone.pk)]["reply_preview"] is None
    assert history[str(hidden.pk)]["reply_preview"] is None
    # The hidden reply's author still reads it whole, quote included.
    mine = _history(actors["member"], room)[str(hidden.pk)]
    assert mine["reply_preview"]["text"] == "public words"
    for row in (gone, hidden):
        row.refresh_from_db()
        assert realtime.message_payload(row, room)["reply_preview"] is None


@pytest.mark.django_db
def test_a_message_without_reply_has_a_null_preview(actors):
    room = _room(actors)
    msg = _say(room, actors["author"], "hello")
    row = _history(actors["member"], room)[str(msg.pk)]
    assert row["reply_to"] is None and row["reply_preview"] is None
    assert realtime.message_payload(msg, room)["reply_preview"] is None


# ── REST = socket = the read by id ──────────────────────────────────────────────


@pytest.fixture
def chat_events():
    seen = []
    names = ("chat.message", "chat.message.edited")
    for name in names:
        subscribe_action(name, seen.append)
    yield seen
    for name in names:
        action_registry._subscribers[name].remove(seen.append)


@pytest.mark.django_db
def test_rest_socket_and_the_read_by_id_carry_the_same_preview(actors, access_scope):
    room = _room(actors)
    original = _say(room, actors["author"], "the papers", [FILE, _image()])
    reply = _say(room, actors["member"], "got them", reply_to=original)
    services.edit_message(message=reply, editor=actors["member"], body="got them, thanks")

    rest = _quote(actors["member"], room, reply)
    by_id = _get(actors["member"], room, reply.pk).json()["reply_preview"]
    reply.refresh_from_db()
    frame = realtime.message_payload(reply, room)["reply_preview"]
    replayed = consumers._replay(room.pk, 0, 50, user_id=actors["member"].pk)
    replay = next(r.payload for r in replayed if r.payload["message_id"] == str(reply.pk))
    read = services.message_for_user(reply.pk, actors["member"].pk)["message"]
    assert rest["thumbnail"] is not None
    for other in (by_id, frame, replay["reply_preview"], read["reply_preview"]):
        assert other == rest


@pytest.mark.django_db
@pytest.mark.parametrize("earlier_shape", [False, True])
def test_the_action_payload_validates_against_its_schema(
    actors, chat_events, settings, earlier_shape
):
    import json
    from pathlib import Path

    from jsonschema import Draft202012Validator

    settings.STAPEL_CHAT = {**settings.STAPEL_CHAT, "EVENTS_CARRY_CONTENT": earlier_shape}
    room = _room(actors)
    original = _say(room, actors["author"], "x", [_image()])
    _say(room, actors["member"], "y", reply_to=original)
    services.post_system_message(room.pk, "chat.room.closed:1")
    schema = json.loads(
        (Path(__file__).resolve().parent.parent / "schemas/emits/chat.message.json").read_text()
    )
    validator = Draft202012Validator(schema)
    quoted = [e.payload for e in chat_events if e.payload.get("reply_preview")]
    assert bool(quoted) is earlier_shape
    for event in chat_events:
        assert not list(validator.iter_errors(event.payload))


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_the_live_frame_carries_the_rest_preview(actors):
    room = await database_sync_to_async(_room)(actors)
    original = await database_sync_to_async(_say)(room, actors["author"], "the papers", [_image()])
    with override_settings(STAPEL_REALTIME={"AUTHORIZE_CACHE_S": 300, "ALLOWED_ORIGINS": []}):
        sock = await _open(room.pk, actors["member"])
        assert sock.connected
        await _subscribed(sock)
        reply = await database_sync_to_async(_say)(
            room, actors["member"], "got them", reply_to=original
        )
        frame = await _next_non_presence(sock)
        while frame.type != wire.LIVE or frame.payload["message_id"] != str(reply.pk):
            frame = await _next_non_presence(sock)
        rest = await database_sync_to_async(_quote)(actors["member"], room, reply)
        assert frame.payload["reply_preview"] == rest
        assert frame.payload["reply_preview"]["thumbnail"]["type"] == "image"
        await sock.communicator.disconnect()


# ── who sees what ───────────────────────────────────────────────────────


@pytest.mark.django_db
def test_the_readers_own_cleared_mark_bounds_the_quote(actors):
    room = _room(actors)
    original = _say(room, actors["author"], "before the mark")
    services.room_participant(room, actors["member"])  # first contact
    assert services.clear_conversation(conversation=room, user=actors["member"])
    reply = _say(room, actors["author"], "about that", reply_to=original)
    mine = _history(actors["member"], room)[str(reply.pk)]
    assert mine["reply_to"] == str(original.pk) and mine["reply_preview"] is None
    assert _get(actors["member"], room, reply.pk).json()["reply_preview"] is None
    assert _get(actors["member"], room, original.pk).status_code == 404
    replayed = consumers._replay(room.pk, 0, 50, user_id=actors["member"].pk)
    assert next(
        r.payload for r in replayed if r.payload["message_id"] == str(reply.pk)
    )["reply_preview"] is None
    # The other reader's view is untouched.
    assert _quote(actors["author"], room, reply)["text"] == "before the mark"


@pytest.mark.django_db
def test_a_reply_to_a_message_of_another_thread_quotes_nothing(actors):
    room = _room(actors)
    elsewhere = _room(actors, title="Other")
    foreign = _say(elsewhere, actors["author"], SECRET)
    reply = _say(room, actors["member"], "x")
    # Not reachable through the API (post_message refuses it); a row written
    # by hand must still not leak the other thread's words.
    Message.objects.filter(pk=reply.pk).update(reply_to=foreign)
    reply.refresh_from_db()
    assert _quote(actors["member"], room, reply) is None
    assert realtime.message_payload(reply, room)["reply_preview"] is None


@pytest.mark.django_db
def test_a_closed_room_stays_readable_quotes_and_by_id(actors):
    room = _room(actors)
    original = _say(room, actors["author"], "first")
    reply = _say(room, actors["member"], "second", reply_to=original)
    services.update_room(conversation=room, actor=actors["staff"], changes={"state": "closed"})
    assert _quote(actors["member"], room, reply)["text"] == "first"
    assert _get(actors["member"], room, reply.pk).status_code == 200


# ── the query budget ────────────────────────────────────────────────────


def _count_history_queries(user, room):
    client = _client(user)
    with CaptureQueriesContext(connection) as ctx:
        r = client.get(f"{URL}/{room.pk}/messages")
    assert r.status_code == 200
    return len(ctx.captured_queries)


@pytest.mark.django_db
def test_a_history_page_costs_no_query_per_reply(actors):
    small, large = _room(actors), _room(actors, title="Busy")
    for room, replies in ((small, 1), (large, 12)):
        original = _say(room, actors["author"], "root", [_image()])
        for i in range(replies):
            _say(room, actors["member"], f"r{i}", reply_to=original)
        services.delete_message(
            message=_say(room, actors["author"], "gone"), actor=actors["author"]
        )
    _history(actors["member"], small)  # warm the provider's per-user caches
    _history(actors["member"], large)
    assert _count_history_queries(actors["member"], large) == _count_history_queries(
        actors["member"], small
    )


@pytest.mark.django_db
def test_a_replay_costs_no_query_per_reply(actors):
    small, large = _room(actors), _room(actors, title="Busy")
    for room, replies in ((small, 1), (large, 12)):
        original = _say(room, actors["author"], "root")
        for i in range(replies):
            _say(room, actors["member"], f"r{i}", reply_to=original)
    counts = []
    for room in (small, large):
        with CaptureQueriesContext(connection) as ctx:
            consumers._replay(room.pk, 0, 50, user_id=actors["member"].pk)
        counts.append(len(ctx.captured_queries))
    assert counts[0] == counts[1]


# ── GET …/messages/{message_id} ─────────────────────────────────────────


@pytest.mark.django_db
def test_read_by_id_answers_what_the_history_lists(actors):
    room = _room(actors)
    original = _say(room, actors["author"], "root", [_image()])
    reply = _say(room, actors["member"], "x", reply_to=original)
    for msg in (original, reply):
        r = _get(actors["member"], room, msg.pk)
        assert r.status_code == 200
        assert r.json() == _history(actors["member"], room)[str(msg.pk)]


@pytest.mark.django_db
def test_read_by_id_access_matrix(actors):
    from stapel_chat.models import Conversation

    room = _room(actors)
    msg = _say(room, actors["author"], SECRET)
    other_room = _room(actors, title="Other")
    other_msg = _say(other_room, actors["author"], "elsewhere")

    assert _get(actors["member"], room, msg.pk).status_code == 200
    # A non-member of the scope: the history's own answer.
    r = _get(actors["outsider"], room, msg.pk)
    assert (r.status_code, r.json()["localizable_error"]) == (403, "error.403.chat_not_participant")
    assert _client(actors["outsider"]).get(f"{URL}/{room.pk}/messages").status_code == 403
    # A message of another conversation through this one: not found.
    r = _get(actors["member"], room, other_msg.pk)
    assert (r.status_code, r.json()["localizable_error"]) == (404, "error.404.chat_message_not_found")
    # An unknown id: the same answer.
    r = _get(actors["member"], room, "00000000-0000-0000-0000-000000000000")
    assert (r.status_code, r.json()["localizable_error"]) == (404, "error.404.chat_message_not_found")
    # A conversation of another scope: not found, as for the history.
    Conversation.objects.filter(pk=other_room.pk).update(scope_key="ws-2")
    r = _get(actors["member"], other_room, other_msg.pk)
    assert (r.status_code, r.json()["localizable_error"]) == (404, "error.404.chat_conversation_not_found")
    # A tombstone reads as a tombstone.
    services.delete_message(message=msg, actor=actors["author"])
    body = _get(actors["member"], room, msg.pk).json()
    assert body["deleted"] is True and body["body"] == "" and body["seq"] == msg.seq


@pytest.mark.django_db
def test_read_by_id_hidden_message_rules(actors):
    room = _room(actors)
    msg = _say(room, actors["author"], SECRET, [FILE])
    services.hide_message(message=msg, actor=actors["staff"], reason="rude")
    member = _get(actors["member"], room, msg.pk).json()
    assert member["hidden"] is True and member["body"] == "" and member["attachments"] == []
    assert member["hide_reason"] == "" and member["hidden_by"] == ""
    author = _get(actors["author"], room, msg.pk).json()
    assert author["body"] == SECRET and author["hide_reason"] == ""
    staff = _get(actors["staff"], room, msg.pk).json()
    assert staff["body"] == SECRET and staff["hide_reason"] == "rude"


@pytest.mark.django_db
def test_read_by_id_in_a_restricted_room(actors):
    room = _access._restricted_room(actors)
    msg = _say(room, actors["author"], SECRET)
    assert _get(actors["author"], room, msg.pk).status_code == 200
    r = _get(actors["member"], room, msg.pk)
    assert (r.status_code, r.json()["localizable_error"]) == (404, "error.404.chat_conversation_not_found")


@pytest.mark.django_db
def test_read_by_id_in_a_direct_thread(user, other_user, operator_user, settings):
    settings.STAPEL_CHAT = {}
    conv = services.create_direct(owner=user, other_user_id=other_user.pk)
    msg = services.post_message(conversation=conv, sender=user, body="hi")
    from rest_framework.test import APIClient

    def get(who):
        c = APIClient()
        c.force_authenticate(user=who)
        return c.get(f"{URL}/{conv.pk}/messages/{msg.pk}")

    assert get(other_user).status_code == 200
    r = get(operator_user)
    assert (r.status_code, r.json()["localizable_error"]) == (403, "error.403.chat_not_participant")


# ── the window around a message ─────────────────────────────────────────


@pytest.mark.django_db
def test_center_on_the_seq_of_a_quoted_original_opens_the_window_around_it(actors):
    room = _room(actors)
    msgs = [_say(room, actors["author"], f"line {i}") for i in range(40)]
    target = msgs[10]
    services.edit_message(message=msgs[3], editor=actors["author"], body="edited")
    reply = _say(room, actors["member"], "about line 10", reply_to=target)
    seq = _quote(actors["member"], room, reply)["seq"]
    assert seq == _get(actors["member"], room, target.pk).json()["seq"]
    r = _client(actors["member"]).get(
        f"{URL}/{room.pk}/messages", {"anchor": seq, "direction": "center", "limit": 10}
    )
    page = r.json()
    ids = [m["id"] for m in page["items"]]
    assert str(target.pk) in ids
    seqs = [m["seq"] for m in page["items"]]
    assert seqs == sorted(seqs, reverse=True)
    position = ids.index(str(target.pk))
    assert position == 5 and len(ids) == 11
    assert page["has_next"] is True and page["has_prev"] is True
