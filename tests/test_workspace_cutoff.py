"""A group goes on without whoever left its owner's workspaces.

The claim: from the moment somebody falls outside, no path of this module
gives them anything written or changed later. ``READS`` is every GET that names
a conversation or lists them; a new one fails until it is asked here too.
"""
import json
import uuid

import pytest
from channels.db import database_sync_to_async
from django.core.cache import cache
from django.utils import timezone

from stapel_chat import boundary, cutoff, presence, realtime, services
from stapel_chat.models import (
    Conversation,
    ConversationKind,
    ConversationParticipant,
    Message,
)

from .space import (  # noqa: F401 — `people` is a fixture
    UNAVAILABLE,
    URL,
    as_user,
    people,
    refused,
    silence_workspaces,
    suspend,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workspaces")]

SECRET = "zebra"


@pytest.fixture
def world(people):  # noqa: F811
    """A group of three; "gone" is suspended after two messages, then the
    others go on: a new message, a reply, an edit, a deletion."""
    me, mate, gone = people["me"], people["mate"], people["gone"]
    conv = services.create_group(owner=me, participant_ids=[mate.pk, gone.pk])
    say = lambda who, body, **kw: services.post_message(  # noqa: E731
        conversation=conv, sender=who, body=body, **kw
    )
    kept = say(mate, "kept")
    changed = say(me, "to be changed")
    removed = say(me, "to be removed")
    last = say(me, "last seen")
    services.mark_read(conversation=conv, user=gone, upto_seq=1)
    suspend(gone)
    late = say(me, SECRET, attachments=[{"type": "file", "key": "file/late.pdf"}])
    services.edit_message(message=changed, editor=me, body=f"{SECRET} edited")
    services.delete_message(message=removed, actor=me)
    answer = say(mate, f"{SECRET} answer", reply_to=kept)
    services.mark_read(conversation=conv, user=mate, upto_seq=99)
    conv.refresh_from_db()
    return dict(
        people, conv=conv, kept=kept, changed=changed, removed=removed,
        last=last, late=late, answer=answer,
    )


def _nothing_later(payload, world):
    text = json.dumps(payload, default=str)
    assert SECRET not in text
    for name in ("late", "answer"):
        assert str(world[name].pk) not in text


def _items(answer):
    assert answer.status_code == 200, answer.content
    return answer.json()["items"]


# ── what is stored ───────────────────────────────────────────────────────


def test_the_mark_is_the_position_before_the_first_message_withheld(world):
    row = ConversationParticipant.objects.get(user=world["gone"])
    assert row.cut_seq == world["last"].rev_seq == 4
    assert not ConversationParticipant.objects.exclude(pk=row.pk).filter(
        cut_seq__isnull=False
    ).exists()


# ── every read ───────────────────────────────────────────────────────────


def _history(client, world):
    base = f"{URL}/{world['conv'].pk}/messages"
    for query in ("", "?limit=1", "?after_seq=0", "?after_seq=4", "?limit=100"):
        page = client.get(f"{base}{query}")
        assert page.status_code in (200, 400)
        _nothing_later(page.json(), world)
    bodies = [m["body"] for m in _items(client.get(base))]
    assert sorted(bodies) == ["kept", "last seen"]


def _detail(client, world):
    got = client.get(f"{URL}/{world['conv'].pk}").json()
    _nothing_later(got, world)
    assert (got["last_seq"], got["can_post"]) == (4, False)
    assert got["unread_count"] == 1  # "last seen"; the changed two are gone
    assert got["last_message"]["body_preview"] == "last seen"
    assert got["updated_at"] == got["last_message"]["created_at"]
    for person in got["participants"]:
        assert person["last_read_seq"] <= 4
        assert person.get("last_delivered_seq", 0) <= 4
        assert not person.get("online")


def _listing(client, world):
    for query in ("", "?search=zebra", "?q=zebra", "?left=true"):
        _nothing_later(client.get(f"{URL}{query}").json(), world)
    (row,) = _items(client.get(URL))
    assert row["last_message"]["body_preview"] == "last seen"
    assert (row["unread_count"], row["last_seq"]) == (1, 4)


def _by_id(client, world):
    base = f"{URL}/{world['conv'].pk}/messages"
    for name in ("late", "answer", "changed", "removed"):
        assert client.get(f"{base}/{world[name].pk}").status_code == 404
    assert client.get(f"{base}/{world['kept'].pk}").json()["body"] == "kept"


def _attachment(client, world):
    where = f"{URL}/{world['conv'].pk}/messages/{world['late'].pk}/attachments/0"
    assert client.get(where).status_code == 404


def _nothing_of_a_conversation(client, world):
    _nothing_later(client.get("/chat/api/v1/capabilities").json(), world)
    assert client.get("/chat/api/v1/support/queue").status_code == 403


READS = {
    "chat-conversation-messages": _history,
    "chat-conversation-detail": _detail,
    "chat-conversations": _listing,
    "chat-message-detail": _by_id,
    "chat-message-attachment": _attachment,
    "chat-capabilities": _nothing_of_a_conversation,
    "chat-support-queue": _nothing_of_a_conversation,
}


def test_every_get_route_is_asked():
    from stapel_chat.urls_v1 import urlpatterns

    gets = {p.name for p in urlpatterns if hasattr(p.callback.view_class, "get")}
    assert gets == set(READS)


@pytest.mark.parametrize("name", sorted(READS))
def test_a_read_gives_nothing_later(world, api_client, name):
    READS[name](as_user(api_client, world["gone"]), world)


@pytest.mark.parametrize("name", ["late", "changed", "removed", "answer"])
def test_a_message_by_id_is_refused(world, api_client, name):
    client = as_user(api_client, world["gone"])
    where = f"{URL}/{world['conv'].pk}/messages/{world[name].pk}"
    for answer in (
        client.patch(where, {"body": "x"}, format="json"),
        client.delete(where),
        client.post(f"{where}/hide", {}, format="json"),
        client.post(f"{where}/unhide", {}, format="json"),
    ):
        assert answer.status_code in (403, 404), answer.content
        _nothing_later(answer.json(), world)


def test_the_answers_of_the_marker_routes_give_nothing_later(world, api_client):
    client = as_user(api_client, world["gone"])
    base = f"{URL}/{world['conv'].pk}"
    for path, body in (
        ("read", {"upto_seq": 99}), ("activity", {"state": "typing"}),
        ("clear", {}), ("rejoin", {}),
    ):
        answer = client.post(f"{base}/{path}", body, format="json")
        if answer.content:
            _nothing_later(answer.json(), world)
    row = ConversationParticipant.objects.get(user=world["gone"])
    assert row.last_read_seq == 4


def test_a_quote_of_a_message_changed_later_is_empty(people):  # noqa: F811
    from stapel_chat.replies import reply_preview

    me, gone = people["me"], people["gone"]
    conv = services.create_group(owner=me, participant_ids=[people["mate"].pk, gone.pk])
    quoted = services.post_message(conversation=conv, sender=me, body="first")
    reply = services.post_message(conversation=conv, sender=me, body="r", reply_to=quoted)
    suspend(gone)
    services.edit_message(message=quoted, editor=me, body=SECRET)
    row = ConversationParticipant.objects.get(user=gone)
    reply = Message.objects.select_related("reply_to", "conversation").get(pk=reply.pk)
    assert reply_preview(reply) is not None
    assert reply_preview(reply, **services.history_bounds(row)) is None


def test_a_subject_card_is_not_shown_to_them(world, monkeypatch):
    from stapel_chat import subjects

    asked = []
    monkeypatch.setattr(
        subjects, "resolve_cards", lambda pairs, **kw: asked.extend(pairs) or {}
    )
    Conversation.objects.filter(pk=world["conv"].pk).update(
        subject_type="listing", subject_key="1"
    )
    conv = Conversation.objects.prefetch_related("participants").get(pk=world["conv"].pk)
    services.subject_cards_for([conv], viewer=world["gone"])
    assert not [a for a in asked if a]


def _text(rows):
    return json.dumps([r.payload for r in rows], default=str)


def test_the_replay_gives_nothing_later(world):
    from stapel_chat.consumers import _replay

    conv, gone, me = world["conv"], world["gone"], world["me"]
    rows = _replay(conv.pk, 0, 100, gone.pk)
    _nothing_later([r.payload for r in rows], world)
    assert "last seen" in _text(rows)
    assert not _replay(conv.pk, 4, 100, gone.pk)
    assert SECRET in _text(_replay(conv.pk, 4, 100, me.pk))


def test_the_functions_name_them_no_more(world):
    parties = services.conversation_participants([str(world["conv"].pk)])
    listed = json.dumps(parties, default=str)
    assert str(world["gone"].pk) not in listed and str(world["mate"].pk) in listed
    assert services.can_report_message(
        reporter_id=world["gone"].pk, message_key=str(world["kept"].pk)
    )
    assert not services.can_report_message(
        reporter_id=world["gone"].pk, message_key=str(world["late"].pk)
    )
    silence_workspaces()
    with pytest.raises(boundary.WorkspaceCheckUnavailable):
        services.conversation_participants([str(world["conv"].pk)])


def test_the_export_holds_only_their_own_words(world):
    from stapel_chat.gdpr import ChatGDPRProvider

    _nothing_later(ChatGDPRProvider().export(world["gone"].pk), world)


def test_the_list_is_ordered_by_what_they_still_have(world, api_client):
    me, gone = world["me"], world["gone"]
    suspend(gone, on=False)
    other = services.create_group(owner=me, participant_ids=[world["mate"].pk, gone.pk])
    services.post_message(conversation=other, sender=me, body="newer")
    suspend(gone)
    services.post_message(conversation=world["conv"], sender=me, body="late again")
    services.post_message(conversation=other, sender=me, body="late too")
    services.post_message(conversation=world["conv"], sender=me, body="and again")
    client = as_user(api_client, gone)
    first = client.get(f"{URL}?limit=1").json()
    assert [r["id"] for r in first["items"]] == [str(other.pk)]


# ── every delivery ───────────────────────────────────────────────────────


@pytest.fixture
def frames(monkeypatch):
    sent = []
    monkeypatch.setattr(
        realtime, "_signal", lambda s, t, p: sent.append((s, t, dict(p)))
    )
    monkeypatch.setattr(
        realtime, "_deliver_frame",
        lambda s, p, seq: sent.append((s, "message", p)) or True,
    )
    monkeypatch.setattr(
        realtime, "revoke_participant",
        lambda cid, uid, reason: sent.append(
            (realtime.conversation_stream(cid), "kick", (str(uid), reason))
        ),
    )
    return sent


@pytest.mark.django_db(transaction=True)
def test_nothing_is_sent_to_them(people, settings, frames, monkeypatch):  # noqa: F811
    from stapel_core.notifications import publish

    settings.STAPEL_CHAT = {
        "NOTIFICATION_TYPES": {"mention": "chat.mention", "reply": "chat.reply"}
    }
    told = []
    monkeypatch.setattr(
        publish, "request_notification", lambda *a, **kw: told.append(kw["user_id"])
    )
    me, mate, gone = people["me"], people["mate"], people["gone"]
    conv = services.create_group(owner=me, participant_ids=[mate.pk, gone.pk])
    theirs = services.post_message(conversation=conv, sender=gone, body="q")
    inbox, stream = realtime.user_stream(gone.pk), realtime.conversation_stream(conv.pk)
    suspend(gone)
    frames.clear()
    services.post_message(
        conversation=conv, sender=me, body=SECRET, reply_to=theirs,
        mention_ids=[gone.pk, mate.pk],
    )
    assert told == [str(mate.pk)]
    assert not [f for f in frames if f[0] == inbox and SECRET in str(f)]
    # Their socket is closed before the shared stream carries the message.
    on_stream = [f for f in frames if f[0] == stream]
    where = next(i for i, f in enumerate(on_stream) if f[1] == "message")
    assert str(gone.pk) in str(on_stream[:where])
    assert realtime.KICK_WORKSPACE_BOUNDARY in str(on_stream[:where])


@pytest.mark.django_db(transaction=True)
def test_typing_reaches_them_no_more(people, frames):  # noqa: F811
    me, mate, gone = people["me"], people["mate"], people["gone"]
    conv = services.create_group(owner=me, participant_ids=[mate.pk, gone.pk])
    services.post_message(conversation=conv, sender=me, body="hi")
    suspend(gone)
    cache.clear()  # the answer typing may use for SIGNAL_ANSWER_S seconds
    frames.clear()
    services.announce_activity(conversation=conv, user=mate, state="typing")
    kinds = [t for _s, t, _p in frames]
    assert len(kinds) == 2 and str(gone.pk) in str(frames[0])
    frames.clear()
    services.announce_activity(conversation=conv, user=gone, state="typing")
    services.mark_read(conversation=conv, user=gone, upto_seq=1)
    assert frames == []


# ── the socket ───────────────────────────────────────────────────────────


def _socket_world():
    from stapel_workspaces.models import Workspace

    from stapel_chat.conftest import _make_user

    from .space import join

    me, gone = _make_user("me", "me@x.com"), _make_user("gone", "gone@x.com")
    ours = Workspace.objects.create(name="A", slug="a", owner=me)
    join(ours, me, role="owner")
    join(ours, gone)
    mate = _make_user("mate", "mate@x.com")
    join(ours, mate)
    conv = services.create_group(owner=me, participant_ids=[mate.pk, gone.pk])
    services.post_message(conversation=conv, sender=me, body="before")
    return me, gone, conv


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_an_open_socket_is_closed_without_the_message():
    from stapel_realtime.close_codes import CLOSE_FORBIDDEN, CLOSE_REVOKED

    from .test_membership_recheck import _open
    from .test_realtime import _subscribed

    db = database_sync_to_async
    me, gone, conv = await db(_socket_world)()
    sock = await _open(conv.pk, gone)
    assert sock.connected
    await _subscribed(sock)
    await db(suspend)(gone)
    await db(services.post_message)(conversation=conv, sender=me, body=SECRET)
    seen = []
    while True:
        event = await sock.communicator.receive_output(timeout=3)
        if event["type"] == "websocket.close":
            break
        seen.append(event.get("text", ""))
    assert event["code"] == CLOSE_REVOKED
    assert SECRET not in "".join(seen)
    again = await _open(conv.pk, gone)
    assert (again.connected, again.close_code) == (False, CLOSE_FORBIDDEN)
    await db(suspend)(gone, on=False)
    cache.clear()  # the last "still outside", good for LIFT_ANSWER_S seconds
    back = await _open(conv.pk, gone)
    assert back.connected
    await back.close()


# ── coming back ──────────────────────────────────────────────────────────


def test_back_inside_they_see_the_whole_interval(world, api_client):
    suspend(world["gone"], on=False)
    client = as_user(api_client, world["gone"])
    bodies = [m["body"] for m in _items(client.get(f"{URL}/{world['conv'].pk}/messages"))]
    assert SECRET in bodies and f"{SECRET} answer" in bodies
    got = client.get(f"{URL}/{world['conv'].pk}").json()
    assert (got["can_post"], got["last_seq"]) == (True, world["conv"].last_seq)
    assert not ConversationParticipant.objects.filter(cut_seq__isnull=False).exists()


def test_a_later_message_does_not_move_the_mark(world):
    services.post_message(conversation=world["conv"], sender=world["me"], body="x")
    assert ConversationParticipant.objects.get(user=world["gone"]).cut_seq == 4


def test_an_older_answer_does_not_undo_a_newer_mark(people):  # noqa: F811
    me, gone = people["me"], people["gone"]
    conv = services.create_group(owner=me, participant_ids=[people["mate"].pk, gone.pk])
    stale = cutoff.ask(conv)  # "everybody is inside"
    suspend(gone)
    services.post_message(conversation=conv, sender=me, body=SECRET)
    conv.refresh_from_db()
    cutoff.store(conv.pk, stale, conv.last_seq)
    assert ConversationParticipant.objects.get(user=gone).cut_seq == 0


# ── nobody answers ───────────────────────────────────────────────────────


@pytest.mark.django_db(transaction=True)
def test_a_system_line_with_no_answer_is_kept_for_later(people, api_client, frames):  # noqa: F811
    from stapel_core.comm import function_registry

    me, mate = people["me"], people["mate"]
    conv = services.create_group(owner=me, participant_ids=[mate.pk])
    services.post_message(conversation=conv, sender=me, body="before")
    working = dict(function_registry._providers)
    silence_workspaces()
    frames.clear()
    services.post_system_message(conv.pk, "chat.call.ended")
    assert not [f for f in frames if f[1] == "message"]
    client = as_user(api_client, mate)
    where = f"{URL}/{conv.pk}/messages"
    refused(client.post(where, {"body": "x"}, format="json"), UNAVAILABLE, 503)
    assert [m["body"] for m in _items(client.get(where))] == ["before"]
    function_registry._providers.update(working)
    cache.clear()  # the last "nobody could say", good for LIFT_ANSWER_S seconds
    assert len(_items(client.get(where))) == 2
    assert client.post(where, {"body": "x"}, format="json").status_code == 201


# ── the owner ────────────────────────────────────────────────────────────


def test_without_the_owner_the_group_is_read_only(world, api_client):
    suspend(world["me"])
    where = f"{URL}/{world['conv'].pk}/messages"
    for name in ("me", "mate"):
        client = as_user(api_client, world[name])
        refused(client.post(where, {"body": "x"}, format="json"))
        assert _items(client.get(where))


def _same_instant(conv):
    ConversationParticipant.objects.filter(conversation=conv).update(
        created_at=timezone.now()
    )
    _as_legacy(conv)


def _as_legacy(conv):
    """Neither an owner stored nor a workspace remembered."""
    Conversation.objects.filter(pk=conv.pk).update(owner=None, owner_derived=None)
    ConversationParticipant.objects.filter(conversation=conv).update(via_workspace=None)
    conv.refresh_from_db()


def test_a_group_with_no_stored_owner_takes_its_first_participant(world):
    conv = world["conv"]
    _as_legacy(conv)
    services.post_message(conversation=conv, sender=world["mate"], body="x")
    conv.refresh_from_db()
    assert (conv.owner, conv.owner_derived) == (world["me"], True)
    # Still cut off, and back once inside, with nothing stored about an owner.
    row = ConversationParticipant.objects.get(user=world["gone"])
    assert row.cut_seq == 4
    _as_legacy(conv)
    suspend(world["gone"], on=False)
    cutoff.lift(world["gone"].pk)
    row.refresh_from_db()
    assert row.cut_seq is None


def test_a_first_participant_who_hid_the_thread_is_derived(world):
    conv = world["conv"]
    services.leave_conversation(conversation=conv, user=world["me"])
    _as_legacy(conv)
    assert cutoff.derive_owner(conv.pk) == world["me"].pk


def test_of_participants_added_at_once_the_first_to_write_is_the_owner(world):
    _same_instant(world["conv"])
    assert cutoff.derive_owner(world["conv"].pk) == world["mate"].pk


def test_a_group_nobody_can_be_derived_for_is_read_only(people, api_client):  # noqa: F811
    conv = services.create_group(owner=people["me"], participant_ids=[people["mate"].pk])
    _same_instant(conv)
    assert cutoff.derive_owner(conv.pk) is None
    client = as_user(api_client, people["mate"])
    where = f"{URL}/{conv.pk}/messages"
    refused(client.post(where, {"body": "x"}, format="json"))
    assert client.get(where).status_code == 200


def test_an_owner_left_with_nobody_inside_still_writes(people, api_client):  # noqa: F811
    me, gone = people["me"], people["gone"]
    conv = services.create_group(owner=me, participant_ids=[gone.pk])
    suspend(gone)
    for _again in range(2):
        services.post_message(conversation=conv, sender=me, body=SECRET)
    client = as_user(api_client, gone)
    assert _items(client.get(f"{URL}/{conv.pk}/messages")) == []


def test_an_owner_alone_still_writes(people):  # noqa: F811
    conv = Conversation.objects.create(kind=ConversationKind.GROUP, owner=people["me"])
    ConversationParticipant.objects.create(conversation=conv, user=people["me"])
    services.post_message(conversation=conv, sender=people["me"], body="note")


def test_an_owner_in_no_workspace_anchors_nobody(people, api_client):  # noqa: F811
    """Two people found in one workspace share it with the owner only if the
    owner is in it. The owner fell out; the list of their workspaces is late."""
    from stapel_core.comm import function_registry

    conv = services.create_group(owner=people["me"], participant_ids=[people["mate"].pk])
    suspend(people["me"])
    stale = {"workspaces": [{"id": str(people["ours"].pk)}]}
    function_registry._providers[boundary.USER_WORKSPACES] = lambda payload: stale
    readers = cutoff.ask(conv)
    assert (readers.outside, readers.writable) == (frozenset(), False)
    client = as_user(api_client, people["mate"])
    refused(client.post(f"{URL}/{conv.pk}/messages", {"body": "x"}, format="json"))


def test_an_erased_owner_is_replaced_and_erasure_needs_no_answer(world, api_client):
    from stapel_core.comm import function_registry

    from stapel_chat.gdpr import ChatGDPRProvider

    working = dict(function_registry._providers)
    silence_workspaces()
    ChatGDPRProvider().delete(world["me"].pk)
    conv = Conversation.objects.get(pk=world["conv"].pk)
    # One candidate is left: nobody has to be asked.
    assert conv.owner_id == cutoff.owner_of(conv) == world["mate"].pk
    # Whoever was cut off reads up to the mark, before and after an answer.
    client = as_user(api_client, world["gone"])
    where = f"{URL}/{conv.pk}/messages"
    for providers in ({}, working):
        function_registry._providers.update(providers)
        cache.clear()
        _nothing_later(client.get(where).json(), world)
    services.post_message(conversation=conv, sender=world["mate"], body=SECRET)
    _nothing_later(client.get(where).json(), world)
    assert ConversationParticipant.objects.get(user=world["gone"]).cut_seq == 4


def test_a_cut_off_participant_s_words_are_exported_and_erased(people, api_client):  # noqa: F811
    """They cannot delete a message themselves; their data rights stay whole."""
    from stapel_chat.gdpr import ChatGDPRProvider

    me, mate, gone = people["me"], people["mate"], people["gone"]
    conv = services.create_group(owner=me, participant_ids=[mate.pk, gone.pk])
    mine = services.post_message(conversation=conv, sender=gone, body="mine")
    suspend(gone)
    services.post_message(conversation=conv, sender=me, body="later")
    client = as_user(api_client, gone)
    refused(client.delete(f"{URL}/{conv.pk}/messages/{mine.pk}"))
    exported = ChatGDPRProvider().export(gone.pk)
    assert [m["body"] for m in exported["messages"]] == ["mine"]
    assert len(exported["participations"]) == 1
    ChatGDPRProvider().delete(gone.pk)
    mine.refresh_from_db()
    assert (mine.body, mine.sender_id) == ("", None) and mine.deleted_at
    assert not ConversationParticipant.objects.filter(user=gone).exists()


# ── a row nobody asked about ─────────────────────────────────────────────


def test_a_participant_saved_by_hand_starts_unconfirmed(world, api_client):
    for name, sees in (("nobody", 0), ("suspended", 0)):
        ConversationParticipant.objects.create(
            conversation=world["conv"], user=world[name]
        )
        client = as_user(api_client, world[name])
        assert len(_items(client.get(f"{URL}/{world['conv'].pk}/messages"))) == sees
    suspend(world["suspended"], on=False)
    cache.clear()  # LIFT_ANSWER_S later
    client = as_user(api_client, world["suspended"])
    assert _items(client.get(f"{URL}/{world['conv'].pk}/messages"))


# ── support ──────────────────────────────────────────────────────────────


def test_an_operator_who_left_support_gets_nothing_later(
    people, api_client, settings  # noqa: F811
):
    settings.STAPEL_CHAT = {"SUPPORT_WORKSPACE_ID": str(people["ours"].pk)}
    customer, gone = people["nobody"], people["gone"]
    conv = services.create_support(customer=customer)
    services.assign_operator(conversation=conv, operator=gone)
    services.post_message(conversation=conv, sender=customer, body="before")
    suspend(gone)
    services.post_message(conversation=conv, sender=customer, body=SECRET)
    client = as_user(api_client, gone)
    page = client.get(f"{URL}/{conv.pk}/messages")
    assert SECRET not in page.content.decode()
    said = client.post(f"{URL}/{conv.pk}/messages", {"body": "x"}, format="json")
    assert said.status_code == 403
    presence.on_connect(customer.pk)
    assert services.presence_for([conv], viewer=gone)[str(customer.pk)]["online"] is False


# ── the audit ────────────────────────────────────────────────────────────


def test_the_audit_counts_and_changes_nothing(world, capsys):
    from django.core.management import CommandError, call_command

    me, gone = world["me"], world["gone"]
    suspend(gone, on=False)
    direct = services.create_direct(owner=me, other_user_id=gone.pk)
    services.create_direct(owner=me, other_user_id=world["mate"].pk)
    ownerless = Conversation.objects.create(kind=ConversationKind.GROUP)
    suspend(gone)
    before = list(ConversationParticipant.objects.order_by("pk").values())
    call_command("chat_audit_workspace_boundary")
    short = capsys.readouterr().out
    assert "no shared workspace: 1 of 2" in short
    assert "outside the owner's workspaces: 1 of 2" in short
    assert "without a derivable owner: 1 of 2" in short
    assert str(direct.pk) not in short
    call_command("chat_audit_workspace_boundary", "--verbose")
    long = capsys.readouterr().out
    for conv in (direct, world["conv"], ownerless):
        assert str(conv.pk) in long
    assert before == list(ConversationParticipant.objects.order_by("pk").values())
    silence_workspaces()
    with pytest.raises(CommandError):
        call_command("chat_audit_workspace_boundary")


def test_an_unknown_reader_is_not_a_participant(world, api_client):
    client = as_user(api_client, world["foreign"])
    assert client.get(f"{URL}/{world['conv'].pk}").status_code in (403, 404)
    assert client.get(f"{URL}/{uuid.uuid4()}").status_code == 404
