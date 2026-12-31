"""What a conversation-list row says its last line is.

A system line carries the message's own ``body`` (the event's code and
argument), attachments are named by the rule notifications use, and every
reader of the row gets both.
"""
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient
from stapel_core.django.cdn import claims

from stapel_chat import services
from stapel_chat.models import Message

from .space import URL as SPACE_URL
from .space import people, suspend  # noqa: F401 — `people` is a fixture

pytestmark = pytest.mark.django_db

URL = "/chat/api/v1/conversations"
MARKER = "video.call.missed:42"


def _client(who) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=who)
    return client


def _row(who, **params):
    answer = _client(who).get(URL, params or None)
    assert answer.status_code == 200, answer.content
    (row,) = answer.json()["items"]
    return row


def _served(who, conv):
    """The newest message as ``who`` reads it on the messages endpoint."""
    answer = _client(who).get(f"{URL}/{conv.pk}/messages")
    assert answer.status_code == 200, answer.content
    return answer.json()["items"][0]


@pytest.fixture
def thread(user, other_user):
    conv = services.create_direct(owner=user, other_user_id=other_user.id)
    services.post_message(conversation=conv, sender=other_user, body="hello")
    return conv


def _every_row(who, conv):
    detail = _client(who).get(f"{URL}/{conv.pk}").json()
    return [_row(who)["last_message"], detail["last_message"]]


def test_a_system_line_carries_the_message_s_own_body(thread, user):
    services.post_system_message(thread.pk, MARKER)
    served = _served(user, thread)
    assert served["body"] == MARKER
    for line in _every_row(user, thread):
        assert line["body"] == served["body"]
        assert (line["kind"], line["seq"]) == (served["kind"], served["seq"])
        assert (line["body_preview"], line["preview_reason"]) == (None, "system")
        assert line["attachment_kind"] == ""


def test_a_labelled_system_line_keeps_its_label(thread, user, settings):
    settings.STAPEL_CHAT = {
        **getattr(settings, "STAPEL_CHAT", {}),
        "SYSTEM_LINE_LABELS": {"video.call.missed": "Missed call"},
    }
    services.post_system_message(thread.pk, MARKER)
    for line in [*_every_row(user, thread), _row(user, search="missed")["last_message"]]:
        assert (line["body_preview"], line["preview_reason"]) == ("Missed call", None)
        assert line["body"] == MARKER


def test_a_text_line_has_an_empty_body(thread, user):
    for line in _every_row(user, thread):
        assert (line["body"], line["body_preview"]) == ("", "hello")


def test_a_hidden_system_line_gives_no_body(thread, user):
    line = services.post_system_message(thread.pk, MARKER)
    Message.objects.filter(pk=line.pk).update(hidden_at=timezone.now())
    for row in _every_row(user, thread):
        assert (row["body"], row["preview_reason"]) == ("", "hidden")


def test_a_retracted_system_line_leaves_nothing(thread, user):
    line = services.post_system_message(thread.pk, MARKER)
    services.retract_system_message(line)
    for row in _every_row(user, thread):
        assert (row["body"], row["body_preview"]) == ("", "hello")


def test_who_left_reads_the_line_the_messages_endpoint_serves(thread, user):
    services.post_system_message(thread.pk, MARKER)
    services.leave_conversation(conversation=thread, user=user)
    assert _client(user).get(URL).json()["items"] == []
    assert _row(user, left="true")["last_message"]["body"] == _served(user, thread)["body"]


def test_a_cleared_history_gives_no_system_line(thread, user):
    services.post_system_message(thread.pk, MARKER)
    services.clear_conversation(conversation=thread, user=user)
    detail = _client(user).get(f"{URL}/{thread.pk}").json()
    assert detail["last_message"] is None


def test_a_stranger_gets_no_row(thread, operator_user):
    services.post_system_message(thread.pk, MARKER)
    client = _client(operator_user)
    assert client.get(URL).json()["items"] == []
    assert client.get(f"{URL}/{thread.pk}").status_code == 403


def test_a_block_withholds_neither_the_message_nor_the_row(
    thread, user, other_user, monkeypatch
):
    services.post_system_message(thread.pk, MARKER)
    monkeypatch.setattr(
        services, "blocked_pairs",
        lambda pairs: {frozenset((str(user.pk), str(other_user.pk)))},
    )
    for who in (user, other_user):
        assert _row(who)["last_message"]["body"] == _served(who, thread)["body"] == MARKER


@pytest.mark.usefixtures("workspaces")
def test_whoever_is_cut_off_does_not_get_a_later_line(people):  # noqa: F811
    me, gone = people["me"], people["gone"]
    conv = services.create_group(owner=me, participant_ids=[people["mate"].pk, gone.pk])
    services.post_system_message(conv.pk, "video.call.ended:5")
    suspend(gone)
    services.post_message(conversation=conv, sender=me, body="after")
    services.post_system_message(conv.pk, MARKER)
    assert _row(gone)["last_message"]["body"] == "video.call.ended:5"
    assert _row(me)["last_message"]["body"] == MARKER
    # Their list is ordered by an instant of its own: a bad anchor is still 400.
    assert _client(gone).get(f"{SPACE_URL}?anchor=junk").status_code == 400


def _files(*types):
    return [{"type": t, "key": f"{t}/{i}.bin"} for i, t in enumerate(types)]


@pytest.mark.parametrize(
    "body, types, kind",
    [
        ("", ("audio",), "audio"),
        ("", ("image", "image"), "photo"),
        ("look", ("image",), "photo"),
        ("", ("video",), "video"),
        ("", ("image", "audio"), "mixed"),
        ("words", (), ""),
    ],
)
def test_the_row_names_the_attachments(thread, user, other_user, body, types, kind):
    services.post_message(
        conversation=thread, sender=other_user, body=body, attachments=_files(*types)
    )
    for line in _every_row(user, thread):
        assert line["attachment_kind"] == kind
        assert line["attachment_count"] == len(types)
        assert line["body"] == ""


@pytest.mark.parametrize("bad", [["image"], {"name": "image"}])
def test_an_unhashable_stored_type_does_not_break_the_list(
    thread, user, other_user, bad
):
    message = services.post_message(
        conversation=thread, sender=other_user, body="", attachments=_files("image")
    )
    rows = Message.objects.filter(pk=message.pk)
    claims.update(rows, attachments=_files(bad))  # past the send path
    for line in _every_row(user, thread):
        assert (line["attachment_kind"], line["attachment_count"]) == ("file", 1)


def test_the_support_queue_row_is_previewed_to_an_operator_not_yet_in_it(
    user, operator_user
):
    conv = services.create_support(customer=user)

    def queued():
        client = _client(operator_user)
        assert client.get(f"{URL}/{conv.pk}/messages").status_code == 403
        answer = client.get("/chat/api/v1/support/queue")
        assert answer.status_code == 200, answer.content
        (row,) = answer.json()["items"]
        line = row["last_message"]
        return line["body"], line["body_preview"], line["attachment_kind"]

    services.post_system_message(conv.pk, MARKER)
    assert queued() == (MARKER, None, "")
    services.post_message(
        conversation=conv, sender=user, body="", attachments=_files("audio")
    )
    assert queued() == ("", None, "audio")
    services.post_message(conversation=conv, sender=user, body="help")
    assert queued() == ("", "help", "")


def test_a_deleted_message_names_no_attachment(thread, user, other_user):
    message = services.post_message(
        conversation=thread, sender=other_user, body="", attachments=_files("image")
    )
    services.delete_message(message=message, actor=other_user)
    for line in _every_row(user, thread):
        assert (line["attachment_kind"], line["preview_reason"]) == ("", "deleted")


@pytest.mark.parametrize(
    "query",
    [
        "?anchor=junk",
        "?anchor=junk&direction=center",
        "?left=true&anchor=junk",
        "?left=true&anchor=junk&direction=center",
        "?left=true&anchor=2026-13-45T00:00:00",
    ],
)
def test_a_malformed_list_anchor_is_400(thread, user, query):
    answer = _client(user).get(f"{URL}{query}")
    assert answer.status_code == 400, answer.content
    assert "anchor" in answer.json()


@pytest.mark.parametrize("direction", ["next", "prev", "center"])
def test_a_malformed_history_anchor_is_400(thread, user, direction):
    answer = _client(user).get(
        f"{URL}/{thread.pk}/messages?anchor=junk&direction={direction}"
    )
    assert answer.status_code == 400, answer.content


def test_the_new_fields_cost_no_query_per_row(user):
    client = _client(user)

    def add(count, start):
        for n in range(start, start + count):
            conv = services.create_group(owner=user, participant_ids=[])
            services.post_message(
                conversation=conv, sender=user, body="", attachments=_files("image")
            )
            if n % 2:
                services.post_system_message(conv.pk, MARKER)

    def queries():
        client.get(URL)  # warm
        with CaptureQueriesContext(connection) as captured:
            rows = client.get(URL, {"limit": 50}).json()["items"]
        return len(rows), len(captured.captured_queries)

    add(1, 0)
    one = queries()
    add(19, 1)
    twenty = queries()
    assert (one[0], twenty[0]) == (1, 20)
    assert one[1] == twenty[1]
