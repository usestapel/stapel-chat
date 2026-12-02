"""Chat's notification requests: mentions, replies, new topics — readers only."""
import pytest

from stapel_chat import services

from . import test_room_access as _access
from .test_room_access import SCOPE, URL, AccessScope, _client

actors = _access.actors
access_scope = _access.access_scope

TYPES = {"mention": "chat_mention", "reply": "chat_reply", "new_topic": "chat_new_topic"}


class NotifyScope(AccessScope):
    audience: list = []

    def can_manage_rooms(self, request, scope_key):
        return True

    def topic_audience(self, scope_key, conversation):
        return list(self.audience)


@pytest.fixture
def sent(monkeypatch):
    out = []

    def _capture(notification_type, user_id=None, **kw):
        out.append((notification_type, user_id, kw))
        return True

    monkeypatch.setattr(
        "stapel_core.notifications.publish.request_notification", _capture
    )
    return out


@pytest.fixture(autouse=True)
def notify_scope(settings, actors, access_scope):
    settings.STAPEL_CHAT = {
        "SCOPE_PROVIDER": "tests.test_notifications.NotifyScope",
        "NOTIFICATION_TYPES": TYPES,
    }
    NotifyScope.members = {str(actors[n].pk) for n in ("author", "staff", "member")}
    NotifyScope.caps = set()
    NotifyScope.audience = []
    yield


def _who(sent, kind=None):
    return sorted((t, u) for t, u, _ in sent if kind is None or t == kind)


def _room(actors):
    return services.create_room(scope_key=SCOPE, title="General", creator=actors["staff"])


@pytest.mark.django_db(transaction=True)
def test_general_chatter_is_quiet(actors, sent):
    room = _room(actors)
    services.post_message(conversation=room, sender=actors["author"], body="hello all")
    assert sent == []


@pytest.mark.django_db(transaction=True)
def test_mentions_reach_readers_only_and_never_the_sender(actors, sent):
    room = _room(actors)
    ids = [str(actors[n].pk) for n in ("member", "outsider", "author")]
    r = _client(actors["author"]).post(
        f"{URL}/{room.pk}/messages", {"body": "@member look", "mention_ids": ids},
        format="json",
    )
    assert r.status_code == 201
    assert _who(sent) == [("chat_mention", str(actors["member"].pk))]
    variables = sent[0][2]["variables"]
    assert variables["preview"] == "@member look"
    assert variables["conversation_id"] == str(room.pk)


@pytest.mark.django_db(transaction=True)
def test_a_reply_notifies_the_parent_author_once_and_mention_wins(actors, sent):
    room = _room(actors)
    parent = services.post_message(conversation=room, sender=actors["member"], body="q")
    services.post_message(
        conversation=room, sender=actors["author"], body="a", reply_to=parent
    )
    assert _who(sent) == [("chat_reply", str(actors["member"].pk))]
    sent.clear()
    services.post_message(
        conversation=room, sender=actors["author"], body="a2", reply_to=parent,
        mention_ids=[str(actors["member"].pk)],
    )
    assert _who(sent) == [("chat_mention", str(actors["member"].pk))]


@pytest.mark.django_db(transaction=True)
def test_a_restricted_room_never_notifies_someone_who_cannot_read_it(actors, sent):
    room = _access._restricted_room(actors)
    services.post_message(
        conversation=room, sender=actors["author"], body="x",
        mention_ids=[str(actors["member"].pk), str(actors["staff"].pk)],
    )
    assert sent == []  # staff holds no read capability yet
    NotifyScope.caps = {(str(actors["staff"].pk), _access.READ_CAP)}
    services.post_message(
        conversation=room, sender=actors["author"], body="y",
        mention_ids=[str(actors["staff"].pk)],
    )
    assert _who(sent) == [("chat_mention", str(actors["staff"].pk))]


@pytest.mark.django_db(transaction=True)
def test_an_idempotent_retry_notifies_nobody_again(actors, sent):
    room = _room(actors)
    for _ in range(2):
        services.post_message(
            conversation=room, sender=actors["author"], body="x",
            client_msg_id="k-1", mention_ids=[str(actors["member"].pk)],
        )
    assert len(sent) == 1


@pytest.mark.django_db(transaction=True)
def test_off_by_default(actors, sent, settings):
    settings.STAPEL_CHAT = {"SCOPE_PROVIDER": "tests.test_notifications.NotifyScope"}
    room = _room(actors)
    parent = services.post_message(conversation=room, sender=actors["member"], body="q")
    services.post_message(
        conversation=room, sender=actors["author"], body="a", reply_to=parent,
        mention_ids=[str(actors["member"].pk)],
    )
    assert sent == []


@pytest.mark.django_db(transaction=True)
def test_a_new_topic_notifies_the_hosts_audience_minus_the_creator(actors, sent):
    NotifyScope.audience = [str(actors[n].pk) for n in ("author", "staff", "member", "outsider")]
    r = _client(actors["staff"]).post(
        URL, {"kind": "group", "membership": "scope", "title": "Roads"}, format="json"
    )
    assert r.status_code == 201
    assert _who(sent) == sorted(
        ("chat_new_topic", str(actors[n].pk)) for n in ("author", "member")
    )
    assert sent[0][2]["variables"]["title"] == "Roads"
    sent.clear()
    services.open_subject_room(scope_key=SCOPE, subject_type="post", subject_key="1")
    assert sent == []
