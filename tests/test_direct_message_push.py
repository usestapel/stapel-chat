"""The direct-message notification, its suppression, and the link every chat
notification carries."""
import pytest

from stapel_chat import notify, services
from stapel_chat.checks import check_direct_message_push
from stapel_chat.conftest import _make_user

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
        "sender_name": "ann",
        "title": "",
        "preview": "hi",
        "attachment_type": "",
        "attachment_kind": "",
        "attachment_count": 0,
    }


IMAGE = {"type": "image", "key": "image/" + "a" * 64}
FILE = {"type": "file", "key": "file/" + "b" * 64}


@pytest.mark.django_db(transaction=True)
def test_an_attachment_only_message_tells_the_template_what_it_carries(
    pair, sent, settings
):
    ann, ben = pair
    settings.STAPEL_CHAT = {**ON, "ATTACHMENT_METADATA": "client"}
    ann.first_name, ann.last_name = "Ann", "Lee"
    ann.save()
    conv = _direct(ann, ben)
    services.post_message(
        conversation=conv, sender=ann, body="", attachments=[IMAGE, FILE]
    )
    variables = sent[0][2]["variables"]
    assert variables["preview"] == ""
    assert variables["sender_name"] == "Ann Lee"
    assert (variables["attachment_type"], variables["attachment_count"]) == ("image", 2)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("attachments, kind", [
    ([IMAGE], "photo"),
    ([IMAGE, {**IMAGE, "key": "image/" + "c" * 64}], "photo"),
    ([FILE], "file"),
    ([IMAGE, FILE], "mixed"),
    ([FILE, IMAGE], "mixed"),
])
def test_one_word_names_all_the_attachments(pair, sent, settings, attachments, kind):
    ann, ben = pair
    settings.STAPEL_CHAT = {**ON, "ATTACHMENT_METADATA": "client"}
    services.post_message(
        conversation=_direct(ann, ben), sender=ann, body="", attachments=attachments
    )
    assert sent[0][2]["variables"]["attachment_kind"] == kind


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("username, first, expected", [
    ("ann@example.com", "", ""),
    ("+15551234567", "", ""),
    ("8 (555) 123-45-67", "", ""),
    ("ann", "+1 555 123 4567", "ann"),
    ("+15551234567", "Ann", "Ann"),
    ("ann2024", "", "ann2024"),
])
def test_a_contact_is_never_a_sender_name(
    pair, sent, settings, username, first, expected
):
    ann, ben = pair
    settings.STAPEL_CHAT = ON
    ann.username, ann.first_name = username, first
    ann.save()
    services.post_message(conversation=_direct(ann, ben), sender=ann, body="hi")
    assert sent[0][2]["variables"]["sender_name"] == expected


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("act", ["delete", "hide"])
def test_a_message_withdrawn_before_the_commit_notifies_nobody(
    pair, sent, settings, act
):
    from django.db import transaction

    ann, ben = pair
    settings.STAPEL_CHAT = ON
    conv = _direct(ann, ben)
    with transaction.atomic():
        msg = services.post_message(conversation=conv, sender=ann, body="secret")
        if act == "delete":
            services.delete_message(message=msg, actor=ann)
        else:
            services.hide_message(message=msg, actor=ben)
    assert sent == []


@pytest.mark.django_db(transaction=True)
def test_an_edit_in_the_same_transaction_sends_the_final_text(pair, sent, settings):
    from django.db import transaction

    ann, ben = pair
    settings.STAPEL_CHAT = ON
    conv = _direct(ann, ben)
    with transaction.atomic():
        msg = services.post_message(conversation=conv, sender=ann, body="draft")
        services.edit_message(message=msg, editor=ann, body="final")
    assert [kw["variables"]["preview"] for _, _, kw in sent] == ["final"]


@pytest.mark.django_db(transaction=True)
def test_a_resend_that_loses_the_race_returns_the_first_row_and_stays_quiet(
    pair, sent, settings, monkeypatch
):
    """The interleaving of two concurrent sends with one key, made
    deterministic: the second looks for its twin before the first commits."""
    ann, ben = pair
    settings.STAPEL_CHAT = ON
    conv = _direct(ann, ben)
    first = services.post_message(
        conversation=conv, sender=ann, body="hi", client_msg_id="k-1"
    )
    real, looked = services._idempotent_twin, []

    def _late(*args):
        looked.append(args)
        return None if len(looked) == 1 else real(*args)

    monkeypatch.setattr(services, "_idempotent_twin", _late)
    second = services.post_message(
        conversation=conv, sender=ann, body="hi", client_msg_id="k-1"
    )
    assert second.pk == first.pk and len(looked) == 2
    assert conv.messages.count() == 1
    assert len(sent) == 1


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


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("builder", [None, ""])
def test_no_builder_is_no_link(pair, sent, settings, caplog, builder):
    """The opt-out: without ``push_url`` the notifications library falls back
    to the type's own ``link``."""
    ann, ben = pair
    settings.STAPEL_CHAT = {**ON, "PUSH_URL_BUILDER": builder}
    services.post_message(conversation=_direct(ann, ben), sender=ann, body="hi")
    assert "push_url" not in sent[0][2]["variables"]
    assert "PUSH_URL_BUILDER" not in caplog.text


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


@pytest.mark.parametrize("raw", ["false", "0", "", "off", "no", "maybe", None])
def test_a_word_for_no_in_the_settings_dict_is_off(settings, raw):
    settings.STAPEL_CHAT = {**ON, "DIRECT_MESSAGE_PUSH": raw}
    assert notify.direct_message_push_enabled() is False


def test_the_axis_is_read_from_the_environment(settings, monkeypatch):
    from stapel_chat.conf import chat_settings

    for raw, expected in (("false", False), ("true", True)):
        monkeypatch.setenv("DIRECT_MESSAGE_PUSH", raw)
        chat_settings.reload()
        assert chat_settings.DIRECT_MESSAGE_PUSH is expected
    monkeypatch.delenv("DIRECT_MESSAGE_PUSH")
    chat_settings.reload()



async def _async_link(**kwargs):
    return "/x"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("builder", [
    f"{__name__}._async_link", "builtins.dict", "stapel_chat.models.Message",
])
def test_a_builder_that_answers_with_no_string_gives_no_link(
    pair, sent, settings, builder
):
    ann, ben = pair
    settings.STAPEL_CHAT = {**ON, "PUSH_URL_BUILDER": builder}
    services.post_message(conversation=_direct(ann, ben), sender=ann, body="hi")
    assert len(sent) == 1
    assert "push_url" not in sent[0][2]["variables"]
