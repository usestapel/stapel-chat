"""The server takes back a system line of its own, for everyone."""
import pytest

from stapel_chat import realtime, services
from stapel_chat.models import Message

from .space import URL, as_user, people, silence_workspaces, suspend  # noqa: F401

pytestmark = pytest.mark.django_db

LINE = "video.call.ended:188"


@pytest.fixture
def emitted(monkeypatch):
    from contextlib import contextmanager

    real, seen = services.mutate_and_emit, []

    @contextmanager
    def watched():
        with real() as emit:
            def spy(name, payload, **kwargs):
                seen.append((name, payload))
                return emit(name, payload, **kwargs)

            yield spy

    monkeypatch.setattr(services, "mutate_and_emit", watched)
    return seen


@pytest.fixture
def frames(monkeypatch):
    sent = []
    monkeypatch.setattr(
        realtime, "_deliver_frame", lambda s, p, seq: sent.append((seq, p)) or True
    )
    return sent


@pytest.fixture
def thread(user, other_user):
    conv = services.create_direct(owner=user, other_user_id=other_user.pk)
    services.post_message(conversation=conv, sender=user, body="hi")
    return conv


@pytest.mark.django_db(transaction=True)
def test_the_line_ends_as_a_deletion_does(thread, emitted, frames):
    line = services.post_system_message(thread.pk, LINE, client_msg_id="call-1")
    emitted.clear()
    frames.clear()
    services.retract_system_message(line)
    row = Message.objects.get(pk=line.pk)
    assert (row.body, row.attachments, row.client_msg_id) == ("", [], "")
    assert row.deleted_at is not None
    assert (row.seq, row.rev_seq) == (line.seq, 3)
    thread.refresh_from_db()
    assert thread.last_seq == 3
    ((name, payload),) = emitted
    assert name == "chat.message.deleted"
    assert (payload["message_id"], payload["sender_id"]) == (str(row.pk), None)
    assert (payload["seq"], payload["rev_seq"]) == (row.seq, 3)
    ((seq, frame),) = frames
    assert (seq, frame["deleted"], frame["body"]) == (3, True, "")
    # The key is free again.
    assert services.post_system_message(thread.pk, LINE, client_msg_id="call-1").pk != row.pk


def test_a_repeated_call_changes_nothing(thread, emitted):
    stale = services.post_system_message(thread.pk, LINE)
    done = services.retract_system_message(stale)
    emitted.clear()
    # The row as it is now, and an instance read before the first call.
    for message in (done, Message(**{
        f.attname: getattr(done, f.attname) for f in Message._meta.concrete_fields
        if f.name != "deleted_at"
    })):
        assert services.retract_system_message(message).rev_seq == done.rev_seq
    thread.refresh_from_db()
    assert emitted == [] and thread.last_seq == done.rev_seq


def test_a_message_somebody_wrote_is_refused(thread, user):
    mine = Message.objects.get(sender=user)
    with pytest.raises(services.NotAuthor):
        services.retract_system_message(mine)
    Message.objects.filter(pk=mine.pk).update(sender=None)  # a detached author
    mine.refresh_from_db()
    with pytest.raises(services.NotAuthor):
        services.retract_system_message(mine)
    mine.refresh_from_db()
    assert mine.body == "hi" and mine.deleted_at is None
    # The other way round stays closed too.
    line = services.post_system_message(thread.pk, LINE)
    with pytest.raises(services.NotAuthor):
        services.delete_message(message=line, actor=user)


def test_a_closed_room_does_not_keep_the_line(user):
    room = services.create_room(scope_key="", creator=user)
    line = services.post_system_message(room.pk, LINE)
    services.update_room(conversation=room, actor=user, changes={"state": "closed"})
    assert services.retract_system_message(line).deleted_at is not None


@pytest.mark.usefixtures("workspaces")
@pytest.mark.parametrize("why", ["outside", "owner outside", "no answer"])
def test_who_sees_the_retraction_follows_the_boundary(people, api_client, why):  # noqa: F811
    """It is a journal write like any other: whoever is not confirmed is marked
    before it, and what they had is not told to have changed."""
    me, mate, gone = people["me"], people["mate"], people["gone"]
    conv = services.create_group(owner=me, participant_ids=[mate.pk, gone.pk])
    line = services.post_system_message(conv.pk, LINE)
    if why == "outside":
        suspend(gone)
    elif why == "owner outside":
        suspend(me)
    else:
        silence_workspaces()
    services.retract_system_message(line)
    marks = {
        p.user.username: (p.cut_seq, p.cut_provisional)
        for p in conv.participants.select_related("user")
    }
    if why == "outside":
        assert marks == {"me": (None, None), "mate": (None, None), "gone": (1, False)}
    else:
        assert marks == {n: (1, True) for n in ("me", "mate", "gone")}
    items = as_user(api_client, gone).get(f"{URL}/{conv.pk}/messages").json()["items"]
    assert items == []
