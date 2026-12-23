"""``DIRECT_MESSAGE_AUTHORIZER``: who may reach whom in a direct thread.

One rule, two acts: opening a thread and writing into one. A thread that
already exists stays readable, and a refusal never says whether the target
does not exist, is blocked or is not to be reached.
"""
import uuid

import pytest
from stapel_core.comm import function, function_registry

from stapel_chat import services
from stapel_chat.authorize import ACTION_OPEN, ACTION_SEND
from stapel_chat.checks import check_direct_message_authorizer
from stapel_chat.models import Conversation

from .test_direct_message_push import ON, _direct, pair, sent  # noqa: F401

pytestmark = pytest.mark.django_db

URL = "/chat/api/v1/conversations"
ASKED: list = []


def refuse(initiator, target_id, context):
    ASKED.append((initiator.pk, target_id, context))
    return False


def broken(initiator, target_id, context):
    raise RuntimeError("directory is down")


def no_verdict(initiator, target_id, context):
    return None


@pytest.fixture(autouse=True)
def _clean():
    ASKED.clear()
    yield
    function_registry._providers.pop("profiles.relationships", None)


def _use(name, **extra):
    return {**extra, "DIRECT_MESSAGE_AUTHORIZER": f"{__name__}.{name}"}


def _open(client, target):
    return client.post(
        URL, {"kind": "direct", "participant_ids": [str(target)]}, format="json"
    )


def test_by_default_anybody_may_write_to_anybody(pair, api_client):  # noqa: F811
    ann, ben = pair
    api_client.force_authenticate(user=ann)
    assert _open(api_client, ben.pk).status_code == 201


@pytest.mark.parametrize("authorizer", ["refuse", "broken", "no_verdict"])
def test_no_yes_opens_no_thread(pair, settings, authorizer):  # noqa: F811
    ann, ben = pair
    settings.STAPEL_CHAT = _use(authorizer)
    with pytest.raises(services.SendRefused):
        _direct(ann, ben)
    assert Conversation.objects.count() == 0


def test_the_authorizer_is_told_who_whom_and_about_what(pair, settings):  # noqa: F811
    ann, ben = pair
    conv = _direct(ann, ben)
    settings.STAPEL_CHAT = _use("refuse", SUBJECT_TYPES={"listing": {"card_function": "x.y"}})
    with pytest.raises(services.SendRefused):
        services.create_direct(
            owner=ann, other_user_id=ben.pk, scope_key="s",
            subject_type="listing", subject_key="7",
        )
    with pytest.raises(services.SendRefused):
        services.post_message(conversation=conv, sender=ben, body="x")
    (who, whom, opening), (sender, target, sending) = ASKED
    assert (who, whom) == (ann.pk, str(ben.pk))
    assert opening.action == ACTION_OPEN and opening.conversation_id is None
    assert (opening.scope_key, opening.subject_type, opening.subject_key) == ("s", "listing", "7")
    assert (sender, target) == (ben.pk, str(ann.pk))
    assert sending.action == ACTION_SEND and sending.conversation_id == str(conv.pk)


@pytest.mark.parametrize("target", [uuid.uuid4(), "not-an-id"])
def test_an_unknown_target_answers_exactly_what_a_refusal_does(
    pair, settings, api_client, target  # noqa: F811
):
    ann, ben = pair
    api_client.force_authenticate(user=ann)
    unknown = _open(api_client, target)
    assert Conversation.objects.count() == 0
    settings.STAPEL_CHAT = _use("refuse")
    refused = _open(api_client, ben.pk)
    assert unknown.status_code == refused.status_code == 403
    assert unknown.json() == refused.json()
    assert unknown.json()["localizable_error"] == "error.403.chat_send_refused"


def test_an_unknown_target_costs_the_same_lookups(
    pair, settings, django_assert_num_queries  # noqa: F811
):
    ann, ben = pair
    calls = []

    @function("profiles.relationships")
    def _nobody(payload):
        calls.append(payload)
        return {"blocked": []}

    settings.STAPEL_CHAT = _use("refuse")
    for target in (ben.pk, uuid.uuid4()):
        with django_assert_num_queries(2):
            with pytest.raises(services.SendRefused):
                services.create_direct(owner=ann, other_user_id=target)
    assert len(calls) == len(ASKED) == 2


def test_a_block_store_outage_does_not_tell_the_two_apart(pair, api_client):  # noqa: F811
    ann, ben = pair

    @function("profiles.relationships")
    def _down(payload):
        raise RuntimeError("down")

    api_client.force_authenticate(user=ann)
    answers = [_open(api_client, t) for t in (ben.pk, uuid.uuid4())]
    assert [a.status_code for a in answers] == [503, 503]
    assert answers[0].json() == answers[1].json()


def test_one_person_spelled_two_ways_is_one_thread(pair):  # noqa: F811
    ann, ben = pair
    first = _direct(ann, ben)
    again = services.create_direct(owner=ann, other_user_id=str(ben.pk).upper())
    assert again.pk == first.pk


@pytest.mark.django_db(transaction=True)
def test_a_denied_pair_keeps_its_history_and_can_add_nothing(
    pair, sent, settings, api_client  # noqa: F811
):
    ann, ben = pair
    settings.STAPEL_CHAT = ON
    conv = _direct(ann, ben)
    msg = services.post_message(conversation=conv, sender=ann, body="before")
    sent.clear()
    settings.STAPEL_CHAT = _use("refuse", **ON)

    with pytest.raises(services.SendRefused):
        services.post_message(conversation=conv, sender=ann, body="after")
    with pytest.raises(services.SendRefused):
        services.edit_message(message=msg, editor=ann, body="after")
    assert sent == []

    api_client.force_authenticate(user=ann)
    reopened = _open(api_client, ben.pk)
    assert reopened.status_code == 201 and reopened.json()["id"] == str(conv.pk)
    history = api_client.get(f"{URL}/{conv.pk}/messages").json()["items"]
    assert [m["body"] for m in history] == ["before"]
    refused = api_client.post(f"{URL}/{conv.pk}/messages", {"body": "x"}, format="json")
    assert refused.status_code == 403
    assert refused.json()["localizable_error"] == "error.403.chat_send_refused"


def test_groups_support_and_system_lines_never_ask(pair, settings):  # noqa: F811
    ann, ben = pair
    conv = _direct(ann, ben)
    settings.STAPEL_CHAT = _use("refuse")
    group = services.create_group(owner=ann, participant_ids=[ben.pk])
    services.post_message(conversation=group, sender=ann, body="all")
    support = services.create_support(customer=ann)
    services.post_message(conversation=support, sender=ann, body="help")
    services.post_system_message(conv.pk, "chat.call.ended")
    assert ASKED == []


@pytest.mark.parametrize("config, ids", [
    ({}, []),
    (ON, ["stapel_chat.W009"]),
    ({**ON, "DIRECT_MESSAGE_AUTHORIZER": f"{__name__}.refuse"}, []),
    ({"DIRECT_MESSAGE_AUTHORIZER": "no.such.thing"}, ["stapel_chat.E023"]),
    ({"DIRECT_MESSAGE_AUTHORIZER": ""}, ["stapel_chat.E023"]),
])
def test_the_boot_check(settings, config, ids):
    settings.STAPEL_CHAT = config
    assert [i.id for i in check_direct_message_authorizer(None)] == ids
