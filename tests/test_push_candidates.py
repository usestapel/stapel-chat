"""Who the ``chat.message`` Action says a message is for.

``push_candidate_ids`` is what the push rules pick before the send-time
filters, so in every case the pushes requested are that list minus the people a
named filter removes, and nobody else.
"""
import inspect
import json
import uuid

import pytest
from channels.db import database_sync_to_async
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from stapel_core.comm import action_registry
from stapel_realtime import envelope as wire

from stapel_chat import notify, presence, services

from .shared_cache import SHARED_CACHES
from . import test_blocks as _blocks
from . import test_notifications as _notifications
from . import test_realtime as _realtime
from . import test_room_access as _access

actors = _access.actors
access_scope = _access.access_scope
sent = _notifications.sent
notify_scope = _notifications.notify_scope
blocking = _blocks.blocking
_clean_provider = _blocks._clean_provider

TYPES = {**_notifications.TYPES, "direct_message": "chat_dm"}
ON = {
    "SCOPE_PROVIDER": "tests.test_notifications.NotifyScope",
    "NOTIFICATION_TYPES": TYPES,
    "DIRECT_MESSAGE_PUSH": True,
}
FIELDS = ("mention_ids", "reply_to_sender_id", "push_candidate_ids")


@pytest.fixture(autouse=True)
def on(notify_scope, settings):
    settings.STAPEL_CHAT = ON


@pytest.fixture
def events(monkeypatch):
    """``[(name, payload)]`` of every ``chat.message*`` Action."""
    seen = []
    real = type(action_registry).validate

    def record(self, name, payload):
        if name.startswith("chat.message"):
            seen.append((name, json.loads(json.dumps(payload))))
        return real(self, name, payload)

    monkeypatch.setattr(type(action_registry), "validate", record)
    return seen


def _ids(actors, *names):
    return sorted(str(actors[n].pk) for n in names)


def _group(actors, *names):
    return services.create_group(
        owner=actors["author"], participant_ids=[actors[n].pk for n in names],
        scope_key=_access.SCOPE,
    )


def _direct(actors):
    return services.create_direct(
        owner=actors["author"], other_user_id=actors["member"].pk,
        scope_key=_access.SCOPE,
    )


def _room(actors):
    return services.create_room(
        scope_key=_access.SCOPE, title="General", creator=actors["staff"]
    )


def _post(actors, conv, events, sent, sender="author", **kw):
    """Send one message; its event payload and ``{pushed user id: type}``."""
    events.clear()
    sent.clear()
    kw.setdefault("body", "x")
    services.post_message(conversation=conv, sender=actors[sender], **kw)
    return _outcome(events, sent)


def _outcome(events, sent):
    [payload] = [p for n, p in events if n == "chat.message"]
    pushed = {user: kind for kind, user, _ in sent}
    assert len(pushed) == len(sent), "one push per person"
    assert set(pushed) <= set(payload["push_candidate_ids"])
    return payload, pushed


def _agree(payload, pushed, expected):
    assert payload["push_candidate_ids"] == expected
    assert sorted(pushed) == expected


# ── the list and the pushes are the same set ────────────────────────────


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("make", [_room, lambda a: _group(a, "member", "staff")])
def test_a_plain_message_is_for_nobody(actors, events, sent, make):
    payload, pushed = _post(actors, make(actors), events, sent)
    _agree(payload, pushed, [])
    assert payload["mention_ids"] == [] and payload["reply_to_sender_id"] is None


@pytest.mark.django_db(transaction=True)
def test_mentions_without_the_sender_each_person_once(actors, events, sent):
    named = [str(actors["member"].pk)] * 2 + [str(actors["author"].pk), "nonsense", ""]
    payload, pushed = _post(actors, _room(actors), events, sent, mention_ids=named)
    _agree(payload, pushed, _ids(actors, "member"))
    assert payload["mention_ids"] == _ids(actors, "author", "member")


@pytest.mark.django_db(transaction=True)
def test_a_one_shot_iterable_of_mentions_reaches_both(actors, events, sent):
    payload, pushed = _post(
        actors, _room(actors), events, sent,
        mention_ids=(str(actors[n].pk) for n in ["member"]),
    )
    _agree(payload, pushed, _ids(actors, "member"))


@pytest.mark.django_db(transaction=True)
def test_a_reply_names_the_author_and_a_mention_of_them_is_still_one_push(
    actors, events, sent
):
    room = _room(actors)
    parent = services.post_message(conversation=room, sender=actors["member"], body="q")
    member = str(actors["member"].pk)

    payload, pushed = _post(actors, room, events, sent, reply_to=parent)
    _agree(payload, pushed, [member])
    assert payload["reply_to_sender_id"] == member and pushed[member] == "chat_reply"

    payload, pushed = _post(
        actors, room, events, sent, reply_to=parent, mention_ids=[member]
    )
    _agree(payload, pushed, [member])
    assert pushed[member] == "chat_mention"
    assert payload["mention_ids"] == [member]
    assert payload["reply_to_sender_id"] == member


@pytest.mark.django_db(transaction=True)
def test_a_reply_to_oneself(actors, events, sent):
    room = _room(actors)
    parent = services.post_message(conversation=room, sender=actors["author"], body="q")
    payload, pushed = _post(actors, room, events, sent, reply_to=parent)
    _agree(payload, pushed, [])
    assert payload["reply_to_sender_id"] == str(actors["author"].pk)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("act, pushed_to_them", [("delete", False), ("hide", True)])
def test_a_reply_to_a_withdrawn_message(actors, events, sent, act, pushed_to_them):
    room = _room(actors)
    parent = services.post_message(conversation=room, sender=actors["member"], body="q")
    if act == "delete":
        parent = services.delete_message(message=parent, actor=actors["member"])
    else:
        parent = services.hide_message(message=parent, actor=actors["staff"])
    payload, pushed = _post(actors, room, events, sent, reply_to=parent)
    _agree(payload, pushed, _ids(actors, "member") if pushed_to_them else [])
    assert payload["reply_to_sender_id"] == str(actors["member"].pk)


@pytest.mark.django_db(transaction=True)
def test_a_direct_message_is_for_the_other_person(actors, events, sent):
    conv = _direct(actors)
    member = str(actors["member"].pk)
    payload, pushed = _post(actors, conv, events, sent)
    _agree(payload, pushed, [member])
    assert pushed[member] == "chat_dm"
    parent = services.post_message(conversation=conv, sender=actors["member"], body="q")
    payload, pushed = _post(
        actors, conv, events, sent, reply_to=parent, mention_ids=[member]
    )
    _agree(payload, pushed, [member])
    assert pushed[member] == "chat_mention"


@pytest.mark.django_db(transaction=True)
def test_a_system_line_is_for_nobody(actors, events, sent):
    conv = _direct(actors)
    events.clear()
    sent.clear()
    services.post_system_message(conv.pk, "chat.something")
    payload, pushed = _outcome(events, sent)
    _agree(payload, pushed, [])
    assert payload["mention_ids"] == [] and payload["reply_to_sender_id"] is None


@pytest.mark.django_db(transaction=True)
def test_a_block_outside_a_direct_thread_changes_neither(
    actors, events, sent, blocking
):
    blocking(blocked=[(actors["author"].pk, actors["member"].pk)])
    payload, pushed = _post(
        actors, _room(actors), events, sent,
        mention_ids=[str(actors["member"].pk)],
    )
    _agree(payload, pushed, _ids(actors, "member"))


@pytest.mark.django_db(transaction=True)
def test_a_refused_direct_send_has_neither(actors, events, sent, blocking):
    conv = _direct(actors)
    blocking(blocked=[(actors["author"].pk, actors["member"].pk)])
    events.clear()
    with pytest.raises(services.SendRefused):
        services.post_message(conversation=conv, sender=actors["author"], body="x")
    assert events == [] and sent == []


@pytest.mark.django_db(transaction=True)
def test_an_idempotent_retry_announces_and_pushes_once(actors, events, sent):
    room = _room(actors)
    events.clear()
    for _ in range(2):
        services.post_message(
            conversation=room, sender=actors["author"], body="x", client_msg_id="k",
            mention_ids=[str(actors["member"].pk)],
        )
    _agree(*_outcome(events, sent), _ids(actors, "member"))


@pytest.mark.django_db(transaction=True)
def test_an_edit_pushes_nobody_and_says_nothing_about_recipients(actors, events, sent):
    conv = _direct(actors)
    msg = services.post_message(conversation=conv, sender=actors["author"], body="a")
    events.clear()
    sent.clear()
    services.edit_message(message=msg, editor=actors["author"], body="b")
    [(name, payload)] = events
    assert name == "chat.message.edited" and sent == []
    assert not set(FIELDS) & set(payload)


@pytest.mark.django_db(transaction=True)
def test_a_moved_copy_has_the_fields_and_does_not_guess_the_mentions(
    actors, events, sent
):
    source, target = _room(actors), _room(actors)
    parent = services.post_message(conversation=source, sender=actors["staff"], body="q")
    msg = services.post_message(
        conversation=source, sender=actors["author"], body="x", reply_to=parent,
        mention_ids=[str(actors["member"].pk)],
    )
    events.clear()
    sent.clear()
    services.move_message(message=msg, target=target, actor=actors["staff"])
    payload, pushed = _outcome(events, sent)
    _agree(payload, pushed, [])
    assert payload["mention_ids"] is None  # not stored, so not known; not "nobody"
    assert payload["reply_to_sender_id"] is None  # the copy replies to nothing
    assert payload["moved_from"] == str(msg.pk)


@pytest.mark.django_db(transaction=True)
def test_with_no_push_configured_the_facts_stay(actors, events, sent, settings):
    settings.STAPEL_CHAT = {"SCOPE_PROVIDER": ON["SCOPE_PROVIDER"]}
    room = _room(actors)
    parent = services.post_message(conversation=room, sender=actors["member"], body="q")
    payload, pushed = _post(
        actors, room, events, sent, reply_to=parent,
        mention_ids=[str(actors["staff"].pk)],
    )
    _agree(payload, pushed, [])
    assert payload["mention_ids"] == _ids(actors, "staff")
    assert payload["reply_to_sender_id"] == str(actors["member"].pk)


@pytest.mark.django_db(transaction=True)
def test_an_http_send_announces_the_same_fields(actors, events, sent):
    room = _room(actors)
    member = str(actors["member"].pk)
    parent = services.post_message(conversation=room, sender=actors["member"], body="q")
    events.clear()
    sent.clear()
    r = _access._client(actors["author"]).post(
        f"{_access.URL}/{room.pk}/messages",
        {"body": "a", "reply_to": str(parent.pk), "mention_ids": [member]},
        format="json",
    )
    assert r.status_code == 201
    payload, pushed = _outcome(events, sent)
    _agree(payload, pushed, [member])
    assert payload["mention_ids"] == [member]
    assert payload["reply_to_sender_id"] == member


# ── the socket sends the same event ─────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_a_socket_send_announces_the_same_fields(actors, events, sent):
    def _setup():
        conv = _group(actors, "member", "staff")
        parent = services.post_message(
            conversation=conv, sender=actors["member"], body="q"
        )
        events.clear()
        sent.clear()
        return conv, parent

    conv, parent = await database_sync_to_async(_setup)()
    sock = await _realtime._open(conv.pk, actors["author"])
    await _realtime._subscribed(sock)
    both = [str(actors["member"].pk), str(actors["staff"].pk)]
    await sock.send("send", {"body": "a", "reply_to": str(parent.pk), "mention_ids": both})
    while (await sock.receive(timeout=3)).type != wire.LIVE:
        pass
    await sock.communicator.disconnect()
    payload, pushed = _outcome(events, sent)
    _agree(payload, pushed, sorted(both))
    assert payload["mention_ids"] == sorted(both)
    assert payload["reply_to_sender_id"] == str(actors["member"].pk)
    assert set(pushed.values()) == {"chat_mention"}


# ── candidates the send-time filters remove ─────────────────────────────


@pytest.mark.django_db(transaction=True)
def test_somebody_who_does_not_read_is_a_candidate_and_gets_nothing(
    actors, events, sent
):
    both = [str(actors[n].pk) for n in ("member", "outsider")]
    payload, pushed = _post(actors, _room(actors), events, sent, mention_ids=both)
    assert payload["push_candidate_ids"] == sorted(both)
    assert sorted(pushed) == _ids(actors, "member")


@pytest.mark.django_db(transaction=True)
def test_somebody_who_left_the_group(actors, events, sent):
    conv = _group(actors, "member")
    services.leave_conversation(conversation=conv, user=actors["member"])
    conv.refresh_from_db()
    # A system line brings nobody back, so they still do not read it.
    events.clear()
    sent.clear()
    services.post_system_message(conv.pk, "chat.something")
    _agree(*_outcome(events, sent), [])
    payload, pushed = _post(
        actors, conv, events, sent, mention_ids=[str(actors["outsider"].pk)]
    )
    assert payload["push_candidate_ids"] == _ids(actors, "outsider")
    assert pushed == {}


@pytest.mark.django_db(transaction=True)
def test_the_workspace_boundary(actors, events, sent, monkeypatch):
    monkeypatch.setattr(notify, "_within_boundary", lambda conv, sender, ids: set())
    payload, pushed = _post(
        actors, _room(actors), events, sent, mention_ids=[str(actors["member"].pk)]
    )
    assert payload["push_candidate_ids"] == _ids(actors, "member") and pushed == {}


@pytest.mark.django_db(transaction=True)
def test_a_direct_message_already_on_screen(actors, events, sent, settings):
    settings.CACHES = SHARED_CACHES
    conv = _direct(actors)
    _agree(*_post(actors, conv, events, sent), _ids(actors, "member"))
    presence.start_viewing(actors["member"].pk, conv.pk, "tab")
    payload, pushed = _post(actors, conv, events, sent)
    assert payload["push_candidate_ids"] == _ids(actors, "member") and pushed == {}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("act", ["delete", "hide"])
def test_a_message_withdrawn_before_the_commit(actors, events, sent, act):
    conv = _direct(actors)
    _agree(*_post(actors, conv, events, sent), _ids(actors, "member"))
    events.clear()
    sent.clear()
    with transaction.atomic():
        msg = services.post_message(
            conversation=conv, sender=actors["author"], body="x"
        )
        if act == "delete":
            services.delete_message(message=msg, actor=actors["author"])
        else:
            services.hide_message(message=msg, actor=actors["member"])
    payload, pushed = _outcome(events, sent)
    assert payload["push_candidate_ids"] == _ids(actors, "member") and pushed == {}


# ── size and cost ───────────────────────────────────────────────────────


@pytest.mark.django_db(transaction=True)
def test_the_lists_are_bounded_by_what_the_message_names(actors, events, sent):
    conv = _room(actors)
    parent = services.post_message(conversation=conv, sender=actors["member"], body="q")
    named = [str(uuid.uuid4()) if isinstance(actors["member"].pk, uuid.UUID) else str(10**6 + i)
             for i in range(200)]
    payload, _ = _post(actors, conv, events, sent, reply_to=parent, mention_ids=named)
    assert len(payload["mention_ids"]) == notify.MAX_MENTIONS
    assert len(payload["push_candidate_ids"]) == notify.MAX_MENTIONS + 1


@pytest.mark.django_db(transaction=True)
def test_the_event_fields_cost_at_most_two_queries(actors):
    conv = _direct(actors)
    member = str(actors["member"].pk)
    parent = services.post_message(conversation=conv, sender=actors["member"], body="q")
    plain = services.post_message(conversation=conv, sender=actors["author"], body="a")
    reply = services.post_message(
        conversation=conv, sender=actors["author"], body="a", reply_to=parent
    )
    reply = type(reply).objects.get(pk=reply.pk)
    for msg, queries in ((plain, 1), (reply, 2)):
        with CaptureQueriesContext(connection) as ran:
            notify.event_fields(msg, conv, [member])
        assert len(ran) == queries
    assert "reply_to" not in reply._state.fields_cache


def test_the_signatures_a_host_calls_are_pinned():
    """Public (MODULE.md §13): a change here is a change to a host's code."""
    assert str(inspect.signature(notify.message_recipients)) == (
        "(msg, conv, mention_ids=()) -> 'dict'"
    )
    assert str(inspect.signature(notify.notification_type)) == "(kind: 'str') -> 'str'"
    assert {"message_recipients", "notification_type"} <= set(notify.__all__)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("value", [5, object()])
@pytest.mark.parametrize("mentions_on", [False, True])
def test_mention_ids_that_are_not_a_list_never_fail_the_send(
    actors, events, sent, settings, value, mentions_on
):
    """As 0.21.2: with mentions off the value is never read and the reply is
    pushed; with them on, the after-commit callback fails and pushes nobody."""
    if not mentions_on:
        settings.STAPEL_CHAT = {**ON, "NOTIFICATION_TYPES": {"reply": "chat_reply"}}
    room = _room(actors)
    parent = services.post_message(conversation=room, sender=actors["member"], body="q")
    payload, pushed = _post(
        actors, room, events, sent, reply_to=parent, mention_ids=value
    )
    assert payload["mention_ids"] is None
    assert payload["push_candidate_ids"] == _ids(actors, "member")
    assert sorted(pushed) == ([] if mentions_on else _ids(actors, "member"))


# ── a later call is not a record of what was pushed ─────────────────────


def _ask(conv, msg):
    msg.refresh_from_db()
    return notify.message_recipients(msg, conv)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("act", ["delete", "hide"])
def test_asked_about_a_withdrawn_message_it_still_names_people(actors, sent, act):
    conv = _direct(actors)
    sent.clear()
    with transaction.atomic():
        msg = services.post_message(
            conversation=conv, sender=actors["author"], body="x"
        )
        if act == "delete":
            services.delete_message(message=msg, actor=actors["author"])
        else:
            services.hide_message(message=msg, actor=actors["member"])
    assert sent == []
    assert list(_ask(conv, msg)) == _ids(actors, "member")


@pytest.mark.django_db(transaction=True)
def test_asked_after_the_read_it_no_longer_names_the_pushed(actors, sent):
    conv = _direct(actors)
    sent.clear()
    msg = services.post_message(conversation=conv, sender=actors["author"], body="x")
    assert [u for _, u, _ in sent] == _ids(actors, "member")
    services.mark_read(conversation=conv, user=actors["member"], upto_seq=msg.seq)
    assert _ask(conv, msg) == {}


@pytest.mark.django_db(transaction=True)
def test_a_failed_request_does_not_show_in_the_answer(actors, monkeypatch):
    def fail(*args, **kw):
        raise RuntimeError("notifications is down")

    monkeypatch.setattr(
        "stapel_core.notifications.publish.request_notification", fail
    )
    conv = _direct(actors)
    msg = services.post_message(conversation=conv, sender=actors["author"], body="x")
    assert list(_ask(conv, msg)) == _ids(actors, "member")


@pytest.mark.django_db(transaction=True)
def test_asked_about_a_moved_copy_it_names_nobody(actors, sent):
    source, target = _room(actors), _room(actors)
    msg = services.post_message(
        conversation=source, sender=actors["author"], body="x",
        mention_ids=[str(actors["member"].pk)],
    )
    copy = services.move_message(message=msg, target=target, actor=actors["staff"])
    assert _ask(target, copy) == {}

