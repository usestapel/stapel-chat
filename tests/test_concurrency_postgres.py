"""Real concurrency on PostgreSQL: the races moderation and topics opened.

Marker ``postgres``, deselected by default; run with
``STAPEL_CHAT_TEST_DATABASE=postgres`` and the libpq ``PG*`` variables
(CI job ``postgres``)::

    pytest tests/test_concurrency_postgres.py -m postgres

Every write in services locks conversation(s) first, by pk when there are
two, then the message row — so none of these may deadlock, and each decision
is taken on the row as it is under the lock.
"""
import threading

import pytest
from django.db import connection

from stapel_chat import services
from stapel_chat.models import Conversation, Message, MessageKind

from . import test_moderation_hardening as _hard
from . import test_room_access as _access
from .test_room_access import SCOPE

actors = _access.actors
access_scope = _access.access_scope
hard_scope = _hard.hard_scope

pytestmark = [pytest.mark.postgres, pytest.mark.django_db(transaction=True)]

ROUNDS = 12


@pytest.fixture(autouse=True)
def _on_postgres():
    if connection.vendor != "postgresql":
        pytest.fail("run with STAPEL_CHAT_TEST_DATABASE=postgres (marker 'postgres')")


def _race(*jobs):
    """Run ``jobs`` at once; return ``[(result, exception), ...]`` in order."""
    from django.db import connection as conn

    barrier = threading.Barrier(len(jobs))
    out = [None] * len(jobs)

    def run(i, job):
        try:
            barrier.wait()
            out[i] = (job(), None)
        except Exception as exc:  # noqa: BLE001
            out[i] = (None, exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=run, args=(i, j)) for i, j in enumerate(jobs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def _room(actors, title="General"):
    return services.create_room(scope_key=SCOPE, title=title, creator=actors["staff"])


def test_hide_racing_an_edit_never_deadlocks_and_the_hide_stays_last(actors):
    room = _room(actors)
    for _ in range(ROUNDS):
        msg = services.post_message(conversation=room, sender=actors["author"], body="v1")
        stale = Message.objects.get(pk=msg.pk)
        (hidden, hide_err), (edited, edit_err) = _race(
            lambda: services.hide_message(message=msg, actor=actors["staff"]),
            lambda: services.edit_message(message=stale, editor=actors["author"], body="v2"),
        )
        assert hide_err is None, hide_err
        assert edit_err is None or isinstance(edit_err, services.MessageHidden), edit_err
        final = Message.objects.get(pk=msg.pk)
        assert final.hidden_at is not None
        # Whatever order they ran in, the hide is the last revision: an edit
        # that lands after it would re-deliver a body to every reader.
        assert final.rev_seq == hidden.rev_seq
        if edited is not None:
            assert edited.rev_seq < hidden.rev_seq


def test_one_message_moved_twice_at_once_moves_once(actors):
    source, a, b = _room(actors, "S"), _room(actors, "A"), _room(actors, "B")
    for _ in range(ROUNDS):
        msg = services.post_message(conversation=source, sender=actors["author"], body="m")
        results = _race(
            lambda: services.move_message(message=msg, target=a, actor=actors["staff"]),
            lambda: services.move_message(message=msg, target=b, actor=actors["staff"]),
        )
        ok = [r for r, e in results if e is None]
        errors = [e for r, e in results if e is not None]
        assert len(ok) == 1, errors
        assert all(isinstance(e, services.MoveRefused) for e in errors), errors
        assert Message.objects.filter(moved_from=msg).count() == 1


def test_opposite_moves_do_not_deadlock(actors):
    a, b = _room(actors, "A"), _room(actors, "B")
    for _ in range(ROUNDS):
        m1 = services.post_message(conversation=a, sender=actors["author"], body="1")
        m2 = services.post_message(conversation=b, sender=actors["member"], body="2")
        results = _race(
            lambda: services.move_message(message=m1, target=b, actor=actors["staff"]),
            lambda: services.move_message(message=m2, target=a, actor=actors["staff"]),
        )
        assert [e for _, e in results] == [None, None]


def test_no_authored_line_lands_after_the_close_marker(actors):
    for _ in range(ROUNDS // 2):
        room = _room(actors)
        stale = Conversation.objects.get(pk=room.pk)
        senders = [
            (lambda: services.post_message(
                conversation=stale, sender=actors["member"], body="late"))
            for _ in range(4)
        ]
        results = _race(
            lambda: services.update_room(
                conversation=room, actor=actors["staff"], changes={"state": "closed"}),
            *senders,
        )
        assert results[0][1] is None, results[0][1]
        assert all(
            e is None or isinstance(e, services.RoomClosed) for _, e in results[1:]
        ), [e for _, e in results]
        marker = Message.objects.get(
            conversation=room, kind=MessageKind.SYSTEM,
            body__startswith=services.SYSTEM_MARKER_ROOM_CLOSED,
        )
        late = Message.objects.filter(conversation=room, sender__isnull=False)
        assert all(m.seq < marker.seq for m in late)


def test_journal_positions_stay_unique_under_hide_unhide_and_sends(actors):
    room = _room(actors)
    target = services.post_message(conversation=room, sender=actors["author"], body="t")
    jobs = []
    for i in range(6):
        jobs.append(lambda: services.hide_message(message=target, actor=actors["staff"]))
        jobs.append(lambda: services.unhide_message(message=target, actor=actors["staff"]))
        jobs.append(lambda i=i: services.post_message(
            conversation=room, sender=actors["member"], body=f"p{i}"))
    results = _race(*jobs)
    assert [e for _, e in results if e is not None] == []
    rows = list(Message.objects.filter(conversation=room))
    seqs = [m.seq for m in rows]
    revs = [m.rev_seq for m in rows]
    assert len(set(seqs)) == len(seqs)
    assert len(set(revs)) == len(revs)
    room.refresh_from_db()
    assert room.last_seq == max(revs)
    # Every position handed out is a message's seq or some revision of one:
    # positions are never shared, and the counter never runs behind a row.
    assert max(seqs) <= room.last_seq


def test_concurrent_resends_with_one_key_are_one_message_and_one_push(
    actors, settings, monkeypatch
):
    sent = []
    monkeypatch.setattr(
        "stapel_core.notifications.publish.request_notification",
        lambda *a, **kw: sent.append(kw["dedup_key"]) or True,
    )
    settings.STAPEL_CHAT = {
        **settings.STAPEL_CHAT,
        "DIRECT_MESSAGE_PUSH": True,
        "NOTIFICATION_TYPES": {"direct_message": "chat_direct_message"},
    }
    conv = services.create_direct(
        owner=actors["author"], other_user_id=actors["member"].pk, scope_key=SCOPE
    )
    for n in range(ROUNDS):
        sent.clear()
        results = _race(*[
            (lambda: services.post_message(
                conversation=conv, sender=actors["author"], body="hi",
                client_msg_id=f"k-{n}"))
            for _ in range(4)
        ])
        assert [e for _, e in results if e is not None] == []
        assert len({m.pk for m, _ in results}) == 1
        assert Message.objects.filter(conversation=conv, client_msg_id=f"k-{n}").count() == 1
        assert len(sent) == 1


def test_setting_a_scope_races_the_same_people_opening_a_thread_there(actors):
    """Whoever is first has the pair's thread in the scope; the other yields."""
    from django.core.management import call_command

    pair = {"owner": actors["author"], "other_user_id": actors["member"].pk}
    for _ in range(ROUNDS):
        old = services.create_direct(**pair)
        (_, set_err), (opened, open_err) = _race(
            lambda: call_command("chat_set_scope_key", "--to", SCOPE, "--all", "--apply"),
            lambda: services.create_direct(**pair, scope_key=SCOPE),
        )
        assert (set_err, open_err) == (None, None)
        old.refresh_from_db()
        there = Conversation.objects.get(kind="direct", scope_key=SCOPE)
        assert opened.pk == there.pk
        assert old.scope_key == (SCOPE if there.pk == old.pk else "")
        Conversation.objects.all().delete()


def test_both_people_of_a_thread_erased_at_once_announce_each_message_once(settings):
    from stapel_core.comm import action_registry, subscribe_action

    from stapel_chat.conftest import _make_user
    from stapel_chat.gdpr import ChatGDPRProvider

    settings.STAPEL_CHAT = {}
    seen = []

    def note(event):
        seen.append((event.event_type, event.payload.get("message_id")))

    names = ("chat.message.deleted", "chat.conversation.deleted")
    for name in names:
        subscribe_action(name, note)
    try:
        for i in range(ROUNDS):
            a, b = (_make_user(f"{n}{i}", f"{n}{i}@example.com") for n in "ab")
            conv = services.create_direct(owner=a, other_user_id=b.pk)
            ids = [
                str(services.post_message(conversation=conv, sender=who, body="x").pk)
                for who in (a, b, a, b)
            ]
            seen.clear()
            results = _race(
                lambda: ChatGDPRProvider().delete(a.pk),
                lambda: ChatGDPRProvider().delete(b.pk),
            )
            assert [e for _r, e in results] == [None, None]
            assert not Conversation.objects.filter(pk=conv.pk).exists()
            gone = [mid for name, mid in seen if name == "chat.message.deleted"]
            assert sorted(gone) == sorted(ids)
            assert [n for n, _ in seen].count("chat.conversation.deleted") == 1
    finally:
        for name in names:
            action_registry._subscribers[name].remove(note)


def test_both_opening_one_conversation_at_once_get_the_same_empty_one(actors):
    from django.contrib.auth import get_user_model

    for i in range(ROUNDS):
        a, b = (
            get_user_model().objects.create_user(
                username=f"open{i}{side}", email=f"open{i}{side}@example.com", password="x"
            )
            for side in "ab"
        )
        first, second = _race(
            lambda: services.create_direct(owner=a, other_user_id=b.pk),
            lambda: services.create_direct(owner=b, other_user_id=a.pk),
        )
        assert first[1] is None and second[1] is None, (first[1], second[1])
        assert first[0].pk == second[0].pk
        for user in (a, b):
            assert not services.inbox_of(Conversation.objects.all(), viewer=user).exists()

        sent = _race(
            lambda: services.post_message(conversation=first[0], sender=a, body="a"),
            lambda: services.post_message(conversation=first[0], sender=b, body="b"),
        )
        assert [err for _, err in sent] == [None, None]
        for user in (a, b):
            assert list(services.inbox_of(Conversation.objects.all(), viewer=user)) == [first[0]]
