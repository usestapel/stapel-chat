"""A direct conversation with no message and no call is shown to nobody.

It exists: everything asked of it by id answers. The first message or call puts
it on both lists and tells both inboxes. Every test is two accounts.
"""
import pytest
from channels.db import database_sync_to_async
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from stapel_chat import services
from stapel_chat.conftest import _make_user
from stapel_chat.models import Conversation, Message, MessageKind
from stapel_chat.realtime import SIGNAL_CLEARED, SIGNAL_INBOX
from stapel_chat.subjects import register_subject_type, reset_subject_types

from .test_realtime import _open_inbox

LIST_URL = "/chat/api/v1/conversations"


def _client(user) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _rows(user, **params):
    response = _client(user).get(LIST_URL, params or None)
    assert response.status_code == 200, response.content
    return response.json()["items"]


def _ids(user, **params):
    return [row["id"] for row in _rows(user, **params)]


def _write_to(user, other, **subject):
    response = _client(user).post(
        LIST_URL,
        {"kind": "direct", "participant_ids": [str(other.pk)], **subject},
        format="json",
    )
    assert response.status_code == 201, response.content
    return Conversation.objects.get(pk=response.json()["id"])


def _send(user, conv, **data):
    response = _client(user).post(f"{LIST_URL}/{conv.pk}/messages", data, format="json")
    assert response.status_code == 201, response.content
    return response.json()


@pytest.fixture
def pair(db):
    a = _make_user("anna", "anna@example.com")
    b = _make_user("boris", "boris@example.com")
    return a, b


@pytest.fixture
def signals(monkeypatch):
    """``(stream, type, payload)`` of every signal that would reach a socket."""
    out = []
    monkeypatch.setattr(
        "stapel_core.comm.signal", lambda stream, type_, payload: out.append((stream, type_, payload))
    )
    return out


@pytest.fixture
def commit(django_capture_on_commit_callbacks):
    return lambda: django_capture_on_commit_callbacks(execute=True)


@pytest.fixture
def pushes(monkeypatch, settings):
    out = []
    monkeypatch.setattr(
        "stapel_core.notifications.publish.request_notification",
        lambda notification_type, user_id=None, **kw: out.append(str(user_id)),
    )
    settings.STAPEL_CHAT = {
        "DIRECT_MESSAGE_PUSH": True,
        "NOTIFICATION_TYPES": {"direct_message": "chat_direct_message"},
    }
    return out


@pytest.fixture
def listing():
    reset_subject_types()
    register_subject_type("listing", {"card_function": "classified.subject_cards"})
    yield {"subject_type": "listing", "subject_key": "listing-1"}
    reset_subject_types()


def _inbox(signals):
    return sorted(
        (stream, payload["conversation_id"])
        for stream, type_, payload in signals
        if type_ in (SIGNAL_INBOX, SIGNAL_CLEARED)
    )


def _both(conv, *users):
    return sorted((f"chat:user:{u.pk}", str(conv.pk)) for u in users)


# ── while it is empty ────────────────────────────────────────────────────


def test_it_is_on_neither_list(pair):
    a, b = pair
    _write_to(a, b)
    assert _ids(a) == []
    assert _ids(b) == []


def test_search_and_the_unread_chip_do_not_find_it(pair, listing):
    a, b = pair
    _write_to(a, b, **listing)
    assert _ids(a, search="boris") == []
    assert _ids(b, search="anna") == []
    assert _ids(a, unread="true") == []
    assert _ids(a, subject="any") == []
    assert _ids(a, subject_type="listing") == []


def test_by_id_it_answers_both_as_before(pair):
    a, b = pair
    conv = _write_to(a, b)
    for user in pair:
        response = _client(user).get(f"{LIST_URL}/{conv.pk}")
        assert response.status_code == 200, response.content
        assert {p["user_id"] for p in response.json()["participants"]} == {
            str(a.pk), str(b.pk)
        }
        assert response.json()["unread_count"] == 0
        assert _client(user).get(f"{LIST_URL}/{conv.pk}/messages").json()["items"] == []
    read = _client(a).post(f"{LIST_URL}/{conv.pk}/read", {"upto_seq": 5}, format="json")
    assert read.status_code == 200
    parties = services.conversation_participants([str(conv.pk)])[str(conv.pk)]
    assert len(parties["participants"]) == 2


def test_writing_to_the_person_again_leads_to_the_same_one(pair, listing):
    a, b = pair
    for subject in ({}, listing):
        first = _write_to(a, b, **subject)
        assert _write_to(a, b, **subject).pk == first.pk
        assert _write_to(b, a, **subject).pk == first.pk
    assert Conversation.objects.count() == 2


def test_creating_it_tells_no_inbox_and_pushes_nobody(pair, signals, pushes, commit):
    a, b = pair
    with commit():
        _write_to(a, b)
        _write_to(b, a)
    assert _inbox(signals) == []
    assert pushes == []


def test_leaving_it_shows_it_to_nobody(pair, signals, commit):
    a, b = pair
    conv = _write_to(a, b)
    with commit():
        assert _client(a).delete(f"{LIST_URL}/{conv.pk}").status_code == 204
    assert _inbox(signals) == []
    assert _ids(a) == []
    assert _ids(a, left="true") == []
    assert _ids(b) == []
    assert _ids(b, search="anna") == []
    with commit():
        assert _client(a).post(f"{LIST_URL}/{conv.pk}/rejoin").status_code in (200, 204)
    assert _ids(a) == []
    assert _inbox(signals) == []


def test_clearing_it_tells_no_inbox(pair, signals, commit):
    a, b = pair
    conv = _write_to(a, b)
    with commit():
        assert _client(a).post(f"{LIST_URL}/{conv.pk}/clear").status_code == 204
    assert _inbox(signals) == []
    assert _ids(a) == []


# ── the first message or call ────────────────────────────────────────────


@pytest.mark.parametrize("subject", [False, True])
def test_the_first_message_shows_it_to_both_live(
    pair, listing, signals, pushes, commit, subject
):
    a, b = pair
    conv = _write_to(a, b, **(listing if subject else {}))
    with commit():
        _send(a, conv, body="hello", client_msg_id="c1")
    assert _inbox(signals) == _both(conv, a, b)
    assert pushes == [str(b.pk)]
    assert _ids(a) == [str(conv.pk)]
    assert _ids(b) == [str(conv.pk)]
    assert _rows(b)[0]["unread_count"] == 1
    assert _ids(b, unread="true") == [str(conv.pk)]
    assert _ids(b, search="hello") == [str(conv.pk)]
    # A retry of the send is the same message.
    assert _send(a, conv, body="hello", client_msg_id="c1")["seq"] == 1


def test_a_call_line_shows_it_to_both_live(pair, signals, commit):
    a, b = pair
    conv = _write_to(a, b)
    with commit():
        services.post_system_message(conv.pk, "video.call.missed", "video-call-1")
    assert _inbox(signals) == _both(conv, a, b)
    assert _ids(a) == _ids(b) == [str(conv.pk)]


def test_a_line_a_host_posts_itself_counts(pair):
    a, b = pair
    conv = _write_to(a, b)
    services.post_message(conversation=conv, kind=MessageKind.SYSTEM, body="shop.order.placed:7")
    assert _ids(a) == _ids(b) == [str(conv.pk)]


@pytest.mark.parametrize("marker", [
    "chat.participant.left", "chat.room.closed", "chat.room.reopened",
    "chat.support.assigned", "chat.support.resolved", "chat.support.reopened",
])
def test_the_librarys_own_records_do_not_count(pair, marker):
    a, b = pair
    conv = _write_to(a, b)
    services.post_message(conversation=conv, kind=MessageKind.SYSTEM, body=f"{marker}:{a.pk}")
    services.post_message(conversation=conv, kind=MessageKind.SYSTEM, body=marker)
    assert _ids(a) == _ids(b) == []


def test_a_person_typing_a_marker_is_a_message(pair):
    a, b = pair
    conv = _write_to(a, b)
    _send(a, conv, body="chat.participant.left")
    assert _ids(b) == [str(conv.pk)]


def test_after_one_left_the_empty_one_a_message_shows_it_to_both(pair, signals, commit):
    a, b = pair
    conv = _write_to(a, b)
    _client(a).delete(f"{LIST_URL}/{conv.pk}")
    with commit():
        _send(b, conv, body="are you there")
    assert _inbox(signals) == _both(conv, a, b)
    assert _ids(a) == _ids(b) == [str(conv.pk)]


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_an_inbox_socket_open_before_the_first_message_receives_it():
    def _setup():
        a = _make_user("anna", "anna@example.com")
        b = _make_user("boris", "boris@example.com")
        return a, b

    a, b = await database_sync_to_async(_setup)()
    socks = [await _open_inbox(a), await _open_inbox(b)]
    for sock in socks:
        await sock.hello()
    conv = await database_sync_to_async(services.create_direct)(owner=a, other_user_id=b.pk)
    for sock in socks:
        assert await sock.communicator.receive_nothing(timeout=0.2)
    await database_sync_to_async(services.post_message)(conversation=conv, sender=a, body="hi")
    for sock in socks:
        frame = await sock.receive(timeout=5)
        assert frame.type == SIGNAL_INBOX
        assert frame.payload["conversation_id"] == str(conv.pk)
        await sock.communicator.disconnect()


# ── having had messages ──────────────────────────────────────────────────


def test_deleting_every_message_leaves_it_listed(pair):
    a, b = pair
    conv = _write_to(a, b)
    sent = _send(a, conv, body="oops")
    response = _client(a).delete(f"{LIST_URL}/{conv.pk}/messages/{sent['id']}")
    assert response.status_code in (200, 204), response.content
    assert Message.objects.get().deleted_at is not None
    assert _ids(a) == _ids(b) == [str(conv.pk)]


def test_a_retracted_line_leaves_it_listed(pair):
    a, b = pair
    conv = _write_to(a, b)
    line = services.post_system_message(conv.pk, "shop.order.placed", "o1")
    services.retract_system_message(line)
    assert _ids(a) == _ids(b) == [str(conv.pk)]


def test_clearing_a_history_leaves_it_listed(pair):
    a, b = pair
    conv = _write_to(a, b)
    _send(a, conv, body="hi")
    _client(a).post(f"{LIST_URL}/{conv.pk}/clear")
    assert _ids(a) == _ids(b) == [str(conv.pk)]


# ── blocked people ───────────────────────────────────────────────────────


def test_a_block_changes_nothing(pair):
    from stapel_core.comm import function, function_registry

    a, b = pair
    spoken = _write_to(a, b)
    _send(a, spoken, body="hi")
    c = _make_user("carol", "carol@example.com")
    silent = _write_to(a, c)

    blocked = [{str(a.pk), str(b.pk)}, {str(a.pk), str(c.pk)}]

    @function("profiles.relationships")
    def _relationships(payload):
        return {"blocked": [p for p in payload["pairs"] if set(map(str, p)) in blocked]}

    try:
        assert _write_to(a, c).pk == silent.pk
        refused = _client(a).post(
            f"{LIST_URL}/{silent.pk}/messages", {"body": "hi"}, format="json"
        )
        assert refused.status_code == 403
        assert _ids(a) == [str(spoken.pk)]
        assert _ids(c) == []
    finally:
        function_registry._providers.pop("profiles.relationships", None)


# ── everything that is not a direct conversation ─────────────────────────


def test_an_empty_group_of_two_is_listed(pair, listing):
    a, b = pair
    plain = services.create_group(owner=a, participant_ids=[b.pk])
    about = services.create_group(owner=a, participant_ids=[b.pk], **listing)
    assert set(_ids(a)) == set(_ids(b)) == {str(plain.pk), str(about.pk)}


def test_an_empty_support_thread_is_listed_and_queued(pair):
    a, b = pair
    conv = services.create_support(customer=a)
    assert _ids(a) == [str(conv.pk)]
    assert list(services.support_queue()) == [conv]
    services.assign_operator(conversation=conv, operator=b)
    assert _ids(b) == [str(conv.pk)]


def test_an_empty_room_is_listed(pair):
    a, _ = pair
    room = services.create_room(scope_key="", title="General", creator=a)
    assert _ids(a) == [str(room.pk)]


# ── pages, counts and queries ────────────────────────────────────────────


def _mix(a, spoken, empty):
    """``spoken`` conversations with a message, ``empty`` without, interleaved."""
    shown = []
    for i in range(max(spoken, empty)):
        if i < spoken:
            other = _make_user(f"s{i}", f"s{i}@example.com")
            conv = services.create_direct(owner=a, other_user_id=other.pk)
            services.post_message(conversation=conv, sender=other, body=f"m{i}")
            shown.append(str(conv.pk))
        if i < empty:
            other = _make_user(f"e{i}", f"e{i}@example.com")
            services.create_direct(owner=a, other_user_id=other.pk)
    return shown[::-1]


def test_pages_are_full_and_walk_every_shown_conversation(db):
    a = _make_user("anna", "anna@example.com")
    shown = _mix(a, spoken=5, empty=9)
    client = _client(a)
    seen, anchor = [], None
    for _ in range(10):
        params = {"limit": 2, **({"anchor": anchor} if anchor else {})}
        page = client.get(LIST_URL, params).json()
        seen.append([row["id"] for row in page["items"]])
        anchor = page.get("next_anchor") or page.get("next")
        if not anchor:
            break
    assert [i for page in seen for i in page] == shown
    assert [len(page) for page in seen if page] == [2, 2, 1]
    assert len(_rows(a, unread="true")) == 5


def test_the_list_asks_the_same_number_of_queries_however_many(db):
    def _count(user):
        with CaptureQueriesContext(connection) as spent:
            _rows(user)
        return len(spent)

    a = _make_user("anna", "anna@example.com")
    b = _make_user("boris", "boris@example.com")
    for user, size in ((a, 1), (b, 6)):
        for i in range(size):
            other = _make_user(f"{user.username}{i}", f"{user.username}{i}@example.com")
            conv = services.create_direct(owner=user, other_user_id=other.pk)
            services.post_message(conversation=conv, sender=other, body="m")
            gone = _make_user(f"{user.username}x{i}", f"{user.username}x{i}@example.com")
            services.create_direct(owner=user, other_user_id=gone.pk)
    assert _count(a) == _count(b)
