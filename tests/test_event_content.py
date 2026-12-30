"""Bus events say which message, never what it says.

An event outlives the message in the outbox, the broker and every subscriber's
store. Three claims: the payload of every Action has exactly the keys listed
here; a subscriber reads the content for one recipient by id
(``chat.message_for_user``); and whatever takes content away says so by id.
"""
import json
from pathlib import Path

import pytest
from django.core.checks import run_checks
from django.db import transaction
from stapel_core.comm import action_registry, call, emit

from stapel_chat import services
from stapel_chat.gdpr import ChatGDPRProvider
from stapel_chat.models import Conversation, ConversationParticipant, Message, MessageKind

from . import test_message_moderation as _moderation
from . import test_room_access as _access
from .space import people, silence_workspaces, suspend  # noqa: F401 — a fixture

pytestmark = pytest.mark.django_db

REPO = Path(__file__).resolve().parent.parent
SECRET = "zebra crossing"
FILE_NAME = "passport-scan.pdf"
FILE = {"key": f"file/{'ab' * 32}", "type": "file", "name": FILE_NAME}
NOTE = "called his neighbour a liar"

actors = _access.actors

MESSAGE = {
    "message_id", "conversation_id", "conversation_kind", "scope_key", "sender_id",
    "seq", "rev_seq", "kind", "reply_to", "has_attachments", "attachment_count",
    "edited", "edited_at", "deleted", "deleted_at", "hidden", "hidden_at",
    "moved_from", "moved_to", "created_at",
}
#: Who ``chat.message`` says it is for: user ids, never content.
RECIPIENTS = {"mention_ids", "reply_to_sender_id", "push_candidate_ids"}
POSITION = {
    "message_id", "conversation_id", "conversation_kind", "scope_key", "sender_id",
    "seq", "rev_seq",
}

#: Every Action of this module and every key it may carry. A key added to a
#: payload fails here until somebody decides that it may outlive the message.
ALLOWED = {
    "chat.message": MESSAGE | RECIPIENTS,
    "chat.message.edited": MESSAGE,
    "chat.message.deleted": POSITION | {"deleted_at"},
    "chat.message.hidden": POSITION | {"hidden_at", "actor_id", "source", "reason_code"},
    "chat.message.unhidden": POSITION | {"actor_id", "source"},
    "chat.message.moved": POSITION
    | {"moved_to", "target_conversation_id", "actor_id", "moved_at"},
    "chat.conversation.created": {
        "conversation_id", "kind", "scope_key", "subject_type", "subject_key",
        "creator_id", "participant_ids", "created_at",
    },
    "chat.conversation.updated": {
        "conversation_id", "scope_key", "subject_type", "subject_key", "actor_id",
        "changed", "room", "updated_at",
    },
    "chat.conversation.deleted": {
        "conversation_id", "kind", "scope_key", "subject_type", "subject_key",
        "merged_into", "deleted_at",
    },
    "chat.support.assigned": {"conversation_id", "operator_id", "scope_key"},
}

LEGACY = {
    "body", "reply_preview", "attachments", "client_msg_id", "hidden_by", "hide_reason",
}


@pytest.fixture
def emitted(monkeypatch):
    """``[(name, payload)]`` of every ``chat.*`` Action, one without a schema or
    a subscriber included."""
    seen = []
    real = type(action_registry).validate

    def record(self, name, payload):
        if name.startswith("chat."):
            seen.append((name, json.loads(json.dumps(payload))))
        return real(self, name, payload)

    monkeypatch.setattr(type(action_registry), "validate", record)
    return seen


def _ids(emitted, name, key="message_id"):
    return [payload[key] for n, payload in emitted if n == name]


@pytest.fixture
def moderated(settings, actors):
    settings.STAPEL_CHAT = {"SCOPE_PROVIDER": "tests.test_message_moderation.ModScope"}
    scope = _moderation.ModScope
    scope.members = {str(actors[n].pk) for n in ("author", "staff", "member")}
    scope.caps = set()
    scope.moderators = {str(actors["staff"].pk)}
    return settings


def _everything(actors, user, other_user, operator_user):
    """One run through every write that emits."""
    author, staff, member = actors["author"], actors["staff"], actors["member"]
    room = services.create_room(scope_key=_access.SCOPE, title="General", creator=staff)
    target = services.create_room(scope_key=_access.SCOPE, title="Other", creator=staff)
    services.update_room(conversation=room, actor=staff, changes={"title": "Renamed"})
    say = lambda who, **kw: services.post_message(  # noqa: E731
        conversation=room, sender=who, body=SECRET, client_msg_id="", **kw
    )
    first = say(author, attachments=[FILE])
    reply = say(member, reply_to=first)
    services.edit_message(message=reply, editor=member, body=f"{SECRET}!")
    services.hide_message(message=first, actor=staff, reason=NOTE)
    services.unhide_message(message=first, actor=staff)
    services.move_message(message=Message.objects.get(pk=first.pk), target=target, actor=staff)
    services.delete_message(message=Message.objects.get(pk=reply.pk), actor=member)
    support = services.create_support(customer=user)
    services.assign_operator(conversation=support, operator=operator_user)
    direct = services.create_direct(owner=user, other_user_id=other_user.pk)
    services.post_message(conversation=direct, sender=other_user, body=SECRET)
    ChatGDPRProvider().delete(user.pk)


# ── what an Action carries ───────────────────────────────────────────────


def test_every_action_carries_exactly_the_listed_keys(
    emitted, moderated, actors, user, other_user, operator_user
):
    _everything(actors, user, other_user, operator_user)
    assert {name for name, _ in emitted} == set(ALLOWED), "an Action nobody listed or drove"
    for name, payload in emitted:
        assert set(payload) == ALLOWED[name], name
    text = json.dumps(emitted)
    for words in (SECRET, FILE_NAME, FILE["key"], NOTE):
        assert words not in text


def test_every_emit_schema_is_listed_and_declares_the_same_keys():
    schemas = {p.stem: json.loads(p.read_text()) for p in (REPO / "schemas/emits").glob("*.json")}
    assert set(schemas) == set(ALLOWED)
    for name, schema in schemas.items():
        current = {k for k, v in schema["properties"].items() if not v.get("deprecated")}
        assert current == ALLOWED[name], name


def test_the_event_says_whether_there_are_attachments(emitted, user, other_user):
    conv = services.create_direct(owner=user, other_user_id=other_user.pk)
    services.post_message(conversation=conv, sender=user, body="", attachments=[FILE, FILE])
    services.post_message(conversation=conv, sender=user, body="x")
    seen = [
        (p["has_attachments"], p["attachment_count"])
        for n, p in emitted if n == "chat.message"
    ]
    assert seen == [(True, 2), (False, 0)]


@pytest.mark.parametrize("code, sent", [
    ("spam", "spam"), ("", ""), ("Called him a liar", ""), ("x" * 65, ""),
])
def test_a_hide_carries_a_code_and_never_words(emitted, user, other_user, code, sent):
    conv = services.create_direct(owner=user, other_user_id=other_user.pk)
    msg = services.post_message(conversation=conv, sender=user, body=SECRET)
    services.hide_message(message=msg, actor=other_user, reason=NOTE, reason_code=code)
    [payload] = [p for n, p in emitted if n == "chat.message.hidden"]
    assert payload["reason_code"] == sent
    assert "reason" not in payload and NOTE not in json.dumps(payload)
    msg.refresh_from_db()
    assert msg.hide_reason == NOTE, "the note is still stored for the moderators"


def test_a_verdicts_reason_code_goes_out(emitted, user, other_user):
    conv = services.create_direct(owner=user, other_user_id=other_user.pk)
    msg = services.post_message(conversation=conv, sender=user, body=SECRET)
    services.apply_verdict(target_key=str(msg.pk), decision="rejected", reason_code="spam")
    [payload] = [p for n, p in emitted if n == "chat.message.hidden"]
    assert (payload["source"], payload["reason_code"]) == ("verdict", "spam")


# ── EVENTS_CARRY_CONTENT ─────────────────────────────────────────────────


def _warnings():
    return [w for w in run_checks() if w.id == "stapel_chat.W020"]


def test_the_setting_restores_the_earlier_payload_and_warns(
    emitted, moderated, actors, user, other_user, operator_user
):
    assert _warnings() == []
    moderated.STAPEL_CHAT = {**moderated.STAPEL_CHAT, "EVENTS_CARRY_CONTENT": True}
    [warning] = _warnings()
    for field in ("body", "reply_preview", "attachments", "reason"):
        assert field in warning.msg

    _everything(actors, user, other_user, operator_user)
    sent = [p for n, p in emitted if n == "chat.message"]
    assert all(set(p) == ALLOWED["chat.message"] | LEGACY for p in sent)
    first, reply = sent[0], sent[1]
    assert first["body"] == SECRET and first["attachments"][0]["key"] == FILE["key"]
    assert reply["reply_preview"]["text"] == SECRET
    [edited] = [p for n, p in emitted if n == "chat.message.edited"]
    assert set(edited) == MESSAGE | LEGACY and edited["body"] == f"{SECRET}!"
    [hidden] = [p for n, p in emitted if n == "chat.message.hidden"]
    assert set(hidden) == ALLOWED["chat.message.hidden"] | {"reason"}
    assert hidden["reason"] == NOTE


@pytest.mark.parametrize("raw, on", [("true", True), ("0", False), ("false", False)])
def test_the_setting_is_read_from_the_environment(monkeypatch, request, raw, on):
    from stapel_chat.conf import chat_settings

    monkeypatch.setenv("EVENTS_CARRY_CONTENT", raw)
    chat_settings.reload()
    request.addfinalizer(chat_settings.reload)
    assert chat_settings.EVENTS_CARRY_CONTENT is on


# ── one message, for one recipient ───────────────────────────────────────


def _ask(msg, user):
    """The comm Function, with the ids as an event carries them."""
    return call("chat.message_for_user", {
        "message_id": str(getattr(msg, "pk", msg)), "user_id": str(getattr(user, "pk", user)),
    })


def _refused(msg, user, status):
    answer = _ask(msg, user)
    assert answer == {"status": status, "message": None}


@pytest.fixture
def thread(user, other_user):
    conv = services.create_direct(owner=user, other_user_id=other_user.pk)
    msg = services.post_message(
        conversation=conv, sender=user, body=SECRET, attachments=[FILE]
    )
    return conv, msg


def test_the_recipient_and_the_author_read_it(thread, user, other_user):
    conv, msg = thread
    answer = services.post_message(
        conversation=conv, sender=other_user, body="yes", reply_to=msg
    )
    for reader in (user, other_user):
        got = _ask(msg, reader)
        assert got["status"] == "ok"
        assert got["message"]["body"] == SECRET
        assert got["message"]["attachments"][0]["key"] == FILE["key"]
        assert got["message"]["conversation_id"] == str(conv.pk)
        assert got["message"]["conversation_title"] == ""
        assert "/signed/" not in json.dumps(got)
    assert _ask(answer, user)["message"]["reply_preview"]["text"] == SECRET


def test_it_is_the_message_as_it_is_now(thread, user, other_user):
    _conv, msg = thread
    services.edit_message(message=msg, editor=user, body="corrected")
    assert _ask(msg, other_user)["message"]["body"] == "corrected"


def test_a_stranger_and_an_unusable_account(thread, operator_user, other_user):
    _conv, msg = thread
    _refused(msg, operator_user, "not_participant")
    _refused(msg, "00000000-0000-4000-8000-000000000000", "not_participant")
    _refused(msg, "garbage", "not_participant")
    other_user.is_active = False
    other_user.save()
    _refused(msg, other_user, "not_participant")


def test_a_message_that_is_not_there(thread, other_user):
    conv, msg = thread
    _refused("garbage", other_user, "not_found")
    _refused("00000000-0000-4000-8000-000000000000", other_user, "not_found")
    conv.delete()
    _refused(msg, other_user, "not_found")


def test_a_deleted_message(thread, user, other_user):
    _conv, msg = thread
    services.delete_message(message=msg, actor=user)
    for reader in (user, other_user):
        _refused(msg, reader, "deleted")


def test_a_hidden_message_is_hidden_from_everybody(moderated, actors):
    _room, msg = _moderation._hidden(actors)
    for name in ("author", "staff", "member"):
        _refused(msg, actors[name], "hidden")


def test_a_message_of_an_erased_sender(user, other_user, operator_user):
    conv = services.create_group(owner=user, participant_ids=[other_user.pk, operator_user.pk])
    msg = services.post_message(conversation=conv, sender=user, body=SECRET)
    ChatGDPRProvider().delete(user.pk)
    _refused(msg, other_user, "deleted")
    _refused(msg, user, "not_participant")


def test_a_stranger_is_not_told_that_it_was_deleted_or_hidden(
    thread, user, other_user, operator_user
):
    conv, msg = thread
    hidden = services.post_message(conversation=conv, sender=user, body=SECRET)
    services.hide_message(message=hidden, actor=other_user)
    services.delete_message(message=msg, actor=user)
    _refused(msg, operator_user, "not_participant")
    _refused(hidden, operator_user, "not_participant")


def test_a_cleared_history_and_a_thread_left(thread, user, other_user):
    conv, msg = thread
    services.clear_conversation(conversation=conv, user=other_user)
    _refused(msg, other_user, "cleared")
    assert _ask(msg, user)["status"] == "ok"
    services.leave_conversation(conversation=conv, user=other_user)
    _refused(msg, other_user, "not_participant")
    later = services.post_message(conversation=conv, sender=user, body="again")
    assert _ask(later, other_user)["status"] == "ok"


def test_a_block_hides_nothing_sent_before_it(thread, other_user):
    """As in the history: the block stops the next message, which therefore
    has no event."""
    from stapel_core.comm import function_registry

    from .test_blocks import BLOCK_FUNCTION  # noqa: F401 — the name under test

    conv, msg = thread
    pair = sorted(str(p) for p in conv.participants.values_list("user_id", flat=True))
    function_registry._providers[BLOCK_FUNCTION] = lambda payload: {"blocked": [pair]}
    with pytest.raises(services.SendRefused):
        services.post_message(conversation=conv, sender=msg.sender, body="more")
    assert _ask(msg, other_user)["status"] == "ok"


def test_a_room_asks_its_policy_and_writes_no_row(moderated, actors):
    room = services.create_room(scope_key=_access.SCOPE, title="General", creator=actors["staff"])
    msg = services.post_message(conversation=room, sender=actors["author"], body=SECRET)
    rows = ConversationParticipant.objects.filter(conversation=room)
    before = rows.count()
    got = _ask(msg, actors["member"])
    assert got["status"] == "ok" and got["message"]["conversation_title"] == "General"
    assert rows.count() == before
    _moderation.ModScope.members.discard(str(actors["member"].pk))
    _refused(msg, actors["member"], "not_participant")


def test_a_provider_that_cannot_answer_is_an_answer(moderated, actors, monkeypatch):
    room = services.create_room(scope_key=_access.SCOPE, title="General", creator=actors["staff"])
    msg = services.post_message(conversation=room, sender=actors["author"], body=SECRET)

    def down(self, user, scope_key):
        raise RuntimeError("down")

    monkeypatch.setattr(_moderation.ModScope, "is_scope_member", down)
    _refused(msg, actors["member"], "unavailable")


@pytest.mark.usefixtures("workspaces")
def test_whoever_is_cut_off_reads_up_to_there(people):  # noqa: F811
    me, gone = people["me"], people["gone"]
    conv = services.create_group(owner=me, participant_ids=[people["mate"].pk, gone.pk])
    kept = services.post_message(conversation=conv, sender=me, body="kept")
    suspend(gone)
    late = services.post_message(conversation=conv, sender=me, body=SECRET)
    assert _ask(kept, gone)["status"] == "ok"
    _refused(late, gone, "not_participant")
    assert _ask(late, people["mate"])["status"] == "ok"


@pytest.mark.usefixtures("workspaces")
def test_a_mark_nobody_can_confirm_is_unavailable(people):  # noqa: F811
    me, mate = people["me"], people["mate"]
    conv = services.create_group(owner=me, participant_ids=[mate.pk])
    silence_workspaces()
    services.post_system_message(conv.pk, "chat.note")
    line = Message.objects.get(conversation=conv)
    _refused(line, mate, "unavailable")
    _refused(line, mate, "unavailable")  # the remembered non-answer too


# ── what takes content away says so ──────────────────────────────────────


def test_an_erasure_emits_each_message_once(emitted, user, other_user, operator_user):
    conv = services.create_group(owner=user, participant_ids=[other_user.pk, operator_user.pk])
    mine = [services.post_message(conversation=conv, sender=user, body=SECRET) for _ in range(3)]
    services.delete_message(message=mine[0], actor=user)
    theirs = services.post_message(conversation=conv, sender=other_user, body="stays")
    emitted.clear()

    with transaction.atomic():
        emit("user.deleted", {"user_id": str(user.pk)})
    gone = [p for n, p in emitted if n == "chat.message.deleted"]
    assert [p["message_id"] for p in gone] == [str(m.pk) for m in mine[1:]]
    assert all(p["sender_id"] is None for p in gone)
    assert len({p["rev_seq"] for p in gone}) == 2
    assert str(theirs.pk) not in json.dumps(emitted)
    assert "chat.conversation.deleted" not in {n for n, _ in emitted}

    emitted.clear()
    with transaction.atomic():
        emit("user.deleted", {"user_id": str(user.pk)})
    assert emitted == []


def test_the_last_erasure_of_a_direct_thread_names_what_went_with_it(
    emitted, thread, user, other_user
):
    conv, mine = thread
    theirs = services.post_message(conversation=conv, sender=other_user, body=SECRET)
    withdrawn = services.post_message(conversation=conv, sender=other_user, body=SECRET)
    services.delete_message(message=withdrawn, actor=other_user)
    emitted.clear()

    ChatGDPRProvider().delete(user.pk)
    assert not Conversation.objects.filter(pk=conv.pk).exists()
    # The erased half first, then the half the cascade took.
    assert _ids(emitted, "chat.message.deleted") == [str(mine.pk), str(theirs.pk)]
    assert _ids(emitted, "chat.conversation.deleted", "conversation_id") == [str(conv.pk)]
    assert emitted[-1][1]["merged_into"] is None

    emitted.clear()
    ChatGDPRProvider().delete(user.pk)
    ChatGDPRProvider().delete(other_user.pk)
    assert emitted == []


def test_an_erasure_cut_short_is_finished_by_the_next_delivery(
    emitted, thread, user, other_user, monkeypatch
):
    conv, _mine = thread
    theirs = services.post_message(conversation=conv, sender=other_user, body=SECRET)

    def crash(self, *args, **kwargs):
        raise RuntimeError("the process died here")

    with monkeypatch.context() as broken:
        broken.setattr(Conversation, "delete", crash)
        with pytest.raises(RuntimeError):
            ChatGDPRProvider().delete(user.pk)
    ChatGDPRProvider().delete(user.pk)
    assert not Conversation.objects.filter(pk=conv.pk).exists()
    assert _ids(emitted, "chat.message.deleted").count(str(theirs.pk)) == 1


def test_a_room_deleted_by_an_operator(emitted, moderated, actors):
    room = services.create_room(scope_key=_access.SCOPE, title="General", creator=actors["staff"])
    ids = [
        str(services.post_message(conversation=room, sender=actors["author"], body=SECRET).pk)
        for _ in range(2)
    ]
    emitted.clear()
    Conversation.objects.filter(pk=room.pk).delete()  # the admin's action
    assert sorted(_ids(emitted, "chat.message.deleted")) == sorted(ids)
    assert _ids(emitted, "chat.conversation.deleted", "conversation_id") == [str(room.pk)]
    assert SECRET not in json.dumps(emitted)


def test_one_row_deleted_by_an_operator(emitted, thread, user):
    _conv, msg = thread
    other = services.post_message(conversation=msg.conversation, sender=user, body=SECRET)
    services.delete_message(message=other, actor=user)
    emitted.clear()
    pk = str(msg.pk)
    msg.delete()
    Message.objects.filter(pk=other.pk).delete()
    assert _ids(emitted, "chat.message.deleted") == [pk]


@pytest.fixture
def outbox(settings, transactional_db):
    """The real outbox table, which the harness does without."""
    from django.db import connection
    from stapel_core.django.outbox.models import OutboxEvent

    with connection.schema_editor() as editor:
        editor.create_model(OutboxEvent)
    settings.STAPEL_COMM = {**settings.STAPEL_COMM, "OUTBOX_ENABLED": True}
    yield OutboxEvent
    with connection.schema_editor() as editor:
        editor.delete_model(OutboxEvent)


@pytest.mark.django_db(transaction=True)
def test_the_outbox_row_commits_with_the_delete_and_is_found_by_message_id(outbox, thread):
    conv, msg = thread
    conv_pk = conv.pk
    rows = outbox.objects.filter(event_json__contains=str(msg.pk))
    assert [r.topic for r in rows] == ["chat.message"]
    assert SECRET not in rows[0].event_json

    with pytest.raises(RuntimeError), transaction.atomic():
        conv.delete()
        assert rows.filter(topic="chat.message.deleted").count() == 1
        raise RuntimeError
    assert rows.filter(topic="chat.message.deleted").count() == 0
    Conversation.objects.get(pk=conv_pk).delete()
    assert rows.filter(topic="chat.message.deleted").count() == 1


def test_a_cascade_asks_nothing_per_message(user, other_user, django_assert_max_num_queries):
    conv = services.create_direct(owner=user, other_user_id=other_user.pk)
    for _ in range(12):
        services.post_message(conversation=conv, sender=user, body="x")
    conv = Conversation.objects.get(pk=conv.pk)
    with django_assert_max_num_queries(30) as spent:
        conv.delete()
    per_row = [q for q in spent if "chat_conversation" in q["sql"] and "SELECT" in q["sql"]]
    assert len(per_row) < 12


def test_a_folded_guest_thread_names_the_thread_its_messages_moved_to(
    emitted, user, other_user, operator_user
):
    kept = services.create_direct(owner=user, other_user_id=other_user.pk)
    services.post_message(conversation=kept, sender=other_user, body="x")
    folded = services.create_direct(owner=operator_user, other_user_id=other_user.pk)
    moved = services.post_message(conversation=folded, sender=operator_user, body=SECRET)
    emitted.clear()
    with transaction.atomic():
        emit("user.merged", {
            "from_user_id": str(operator_user.pk), "into_user_id": str(user.pk),
        })
    [payload] = [p for n, p in emitted if n == "chat.conversation.deleted"]
    assert payload["conversation_id"] == str(folded.pk)
    assert payload["merged_into"] == str(kept.pk)
    assert _ids(emitted, "chat.message.deleted") == []
    moved.refresh_from_db()
    assert moved.conversation_id == kept.pk


def test_a_system_line_carries_its_marker_nowhere(emitted, user, other_user):
    conv = services.create_direct(owner=user, other_user_id=other_user.pk)
    services.post_system_message(conv.pk, "video.call.ended:188")
    [payload] = [p for n, p in emitted if n == "chat.message"]
    assert payload["kind"] == MessageKind.SYSTEM
    assert "video.call.ended" not in json.dumps(payload)
    line = Message.objects.get(conversation=conv)
    assert _ask(line, user)["message"]["body"] == "video.call.ended:188"
