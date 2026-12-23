"""The direct-message notification, its suppression, and the link every chat
notification carries."""
import pytest
from channels.db import database_sync_to_async

from stapel_chat import notify, presence, services
from stapel_chat.checks import check_direct_message_push
from stapel_chat.conftest import _make_user

from .test_realtime import _open, _subscribed

TYPES = {
    "mention": "chat_mention",
    "reply": "chat_reply",
    "new_topic": "chat_new_topic",
    "direct_message": "chat_direct_message",
}
ON = {"DIRECT_MESSAGE_PUSH": True, "NOTIFICATION_TYPES": TYPES}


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


@pytest.fixture
def pair(db):
    return (
        _make_user("ann", "ann@example.com"),
        _make_user("ben", "ben@example.com"),
    )


def _direct(a, b):
    return services.create_direct(owner=a, other_user_id=b.pk)


def _who(sent):
    return [(t, u) for t, u, _ in sent]


@pytest.mark.django_db(transaction=True)
def test_off_by_default_a_direct_message_requests_nothing_extra(
    pair, sent, settings
):
    ann, ben = pair
    settings.STAPEL_CHAT = {"NOTIFICATION_TYPES": TYPES}
    conv = _direct(ann, ben)
    parent = services.post_message(conversation=conv, sender=ben, body="q")
    assert sent == []
    services.post_message(conversation=conv, sender=ann, body="a", reply_to=parent)
    assert _who(sent) == [("chat_reply", str(ben.pk))]


@pytest.mark.django_db(transaction=True)
def test_an_open_thread_silences_the_direct_kind_only(pair, sent, settings):
    """Suppression belongs to the new kind: a reply is still requested."""
    ann, ben = pair
    settings.STAPEL_CHAT = ON
    conv = _direct(ann, ben)
    parent = services.post_message(conversation=conv, sender=ben, body="q")
    sent.clear()
    presence.watch(ben.pk, conv.pk, "socket-1")
    services.post_message(conversation=conv, sender=ann, body="a", reply_to=parent)
    assert _who(sent) == [("chat_reply", str(ben.pk))]


@pytest.mark.django_db(transaction=True)
def test_on_the_other_participant_is_notified_once(pair, sent, settings):
    ann, ben = pair
    settings.STAPEL_CHAT = ON
    conv = _direct(ann, ben)
    msg = services.post_message(conversation=conv, sender=ann, body="hi")
    assert _who(sent) == [("chat_direct_message", str(ben.pk))]
    kw = sent[0][2]
    assert kw["dedup_key"] == f"chat.direct_message.{msg.pk}.{ben.pk}"
    assert kw["variables"] == {
        "conversation_id": str(conv.pk),
        "object_type": "conversation",
        "object_id": str(conv.pk),
        "push_url": f"/chat/{conv.pk}?message={msg.pk}",
        "message_id": str(msg.pk),
        "sender_id": str(ann.pk),
        "title": "",
        "preview": "hi",
    }


@pytest.mark.django_db(transaction=True)
def test_an_idempotent_resend_notifies_once(pair, sent, settings):
    ann, ben = pair
    settings.STAPEL_CHAT = ON
    conv = _direct(ann, ben)
    for _ in range(2):
        services.post_message(
            conversation=conv, sender=ann, body="hi", client_msg_id="k-1"
        )
    assert len(sent) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mention, expected", [(False, "chat_reply"), (True, "chat_mention")])
def test_a_reply_or_mention_replaces_the_direct_notification(
    pair, sent, settings, mention, expected
):
    ann, ben = pair
    settings.STAPEL_CHAT = ON
    conv = _direct(ann, ben)
    parent = services.post_message(conversation=conv, sender=ben, body="q")
    sent.clear()
    services.post_message(
        conversation=conv, sender=ann, body="a", reply_to=parent,
        mention_ids=[str(ben.pk)] if mention else (),
    )
    assert _who(sent) == [(expected, str(ben.pk))]


@pytest.mark.django_db(transaction=True)
def test_groups_support_and_system_lines_stay_quiet(pair, sent, settings):
    ann, ben = pair
    settings.STAPEL_CHAT = ON
    group = services.create_group(owner=ann, participant_ids=[ben.pk])
    services.post_message(conversation=group, sender=ann, body="all")
    support = services.create_support(customer=ann)
    services.post_message(conversation=support, sender=ann, body="help")
    services.post_system_message(_direct(ann, ben).pk, "chat.call.ended")
    assert sent == []


@pytest.mark.django_db(transaction=True)
def test_a_recipient_with_the_thread_open_gets_nothing_until_they_leave(
    pair, sent, settings
):
    ann, ben = pair
    settings.STAPEL_CHAT = ON
    conv = _direct(ann, ben)
    presence.watch(ben.pk, conv.pk, "socket-1")
    services.post_message(conversation=conv, sender=ann, body="seen live")
    assert sent == []
    # The sender's own open thread says nothing about the recipient.
    presence.watch(ann.pk, conv.pk, "socket-2")
    presence.unwatch(ben.pk, conv.pk, "socket-1")
    services.post_message(conversation=conv, sender=ann, body="gone")
    assert _who(sent) == [("chat_direct_message", str(ben.pk))]


@pytest.mark.django_db(transaction=True)
def test_another_thread_being_open_does_not_suppress(pair, sent, settings):
    ann, ben = pair
    settings.STAPEL_CHAT = ON
    conv = _direct(ann, ben)
    other = services.create_group(owner=ann, participant_ids=[ben.pk])
    presence.watch(ben.pk, other.pk, "socket-1")
    services.post_message(conversation=conv, sender=ann, body="hi")
    assert len(sent) == 1


@pytest.mark.django_db(transaction=True)
def test_a_read_marker_already_past_the_message_suppresses(pair, sent, settings):
    ann, ben = pair
    settings.STAPEL_CHAT = ON
    conv = _direct(ann, ben)
    services.mark_read(conversation=conv, user=ben, upto_seq=1000)
    services.post_message(conversation=conv, sender=ann, body="hi")
    assert sent == []


@pytest.mark.django_db(transaction=True)
def test_a_block_stops_the_message_and_its_push(pair, sent, settings):
    from stapel_core.comm import function, function_registry

    ann, ben = pair
    settings.STAPEL_CHAT = ON
    conv = _direct(ann, ben)

    @function("profiles.relationships")
    def _all_blocked(payload):
        return {"blocked": payload["pairs"]}

    try:
        for sender in (ann, ben):
            with pytest.raises(services.SendRefused):
                services.post_message(conversation=conv, sender=sender, body="x")
    finally:
        function_registry._providers.pop("profiles.relationships", None)
    assert sent == []


@pytest.mark.django_db(transaction=True)
def test_all_four_kinds_carry_the_link(pair, sent, settings):
    ann, ben = pair
    settings.STAPEL_CHAT = ON
    conv = _direct(ann, ben)
    first = services.post_message(conversation=conv, sender=ben, body="q")
    services.post_message(conversation=conv, sender=ann, body="a", reply_to=first)
    services.post_message(
        conversation=conv, sender=ann, body="@ben", mention_ids=[str(ben.pk)]
    )
    room = services.create_room(scope_key="", title="T", creator=ann)
    with pytest.MonkeyPatch.context() as mp:
        from stapel_chat.scope import DefaultScopeProvider

        mp.setattr(
            DefaultScopeProvider, "topic_audience", lambda *a: [str(ben.pk)],
            raising=False,
        )
        mp.setattr("stapel_chat.notify._readers", lambda conv, ids: set(ids))
        notify.schedule_topic_notifications(room, ann)
    by_type = {t: kw["variables"] for t, _, kw in sent}
    assert set(by_type) == set(TYPES.values())
    for name, variables in by_type.items():
        url = variables["push_url"]
        assert url.startswith(f"/chat/{variables['conversation_id']}")
        assert ("?message=" in url) == (name != "chat_new_topic")


def custom_url(*, kind, conversation, message):
    return f"/m/{kind}/{conversation.pk}"


def broken_url(**kwargs):
    raise RuntimeError("no route")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("builder, expected", [
    ("custom_url", "/m/direct_message/{}"),
    ("broken_url", None),
])
def test_the_route_is_the_hosts_and_its_failure_costs_only_the_link(
    pair, sent, settings, builder, expected
):
    ann, ben = pair
    settings.STAPEL_CHAT = {
        **ON, "PUSH_URL_BUILDER": f"{__name__}.{builder}",
    }
    conv = _direct(ann, ben)
    services.post_message(conversation=conv, sender=ann, body="hi")
    url = sent[0][2]["variables"].get("push_url")
    assert url == (expected.format(conv.pk) if expected else None)


@pytest.mark.django_db
@pytest.mark.parametrize("config, served, warned", [
    ({}, False, False),
    ({"DIRECT_MESSAGE_PUSH": True}, False, True),
    (ON, True, False),
])
def test_capabilities_and_the_boot_check_report_the_axis(
    pair, api_client, settings, config, served, warned
):
    settings.STAPEL_CHAT = config
    api_client.force_authenticate(user=pair[0])
    body = api_client.get("/chat/api/v1/capabilities").json()
    assert body["direct_message_push"] is served
    assert [i.id for i in check_direct_message_push(None)] == (
        ["stapel_chat.W008"] if warned else []
    )


def test_the_axis_is_read_from_the_environment(settings, monkeypatch):
    from stapel_chat.conf import chat_settings

    for raw, expected in (("false", False), ("true", True)):
        monkeypatch.setenv("DIRECT_MESSAGE_PUSH", raw)
        chat_settings.reload()
        assert chat_settings.DIRECT_MESSAGE_PUSH is expected
    monkeypatch.delenv("DIRECT_MESSAGE_PUSH")
    chat_settings.reload()


# ── the conversation socket holds the lease ──────────────────────────────


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_an_open_socket_suppresses_and_closing_it_restores(sent, settings):
    settings.STAPEL_CHAT = ON

    def _setup():
        a = _make_user("sam", "sam@example.com")
        b = _make_user("tia", "tia@example.com")
        return a, b, _direct(a, b)

    ann, ben, conv = await database_sync_to_async(_setup)()

    def _send(body):
        return database_sync_to_async(services.post_message)(
            conversation=conv, sender=ann, body=body
        )

    client = await _subscribed(await _open(conv.pk, ben))
    await _send("open")
    assert sent == []
    await client.close()
    await _send("closed")
    assert _who(sent) == [("chat_direct_message", str(ben.pk))]
