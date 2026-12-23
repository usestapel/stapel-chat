"""``DIRECT_MESSAGE_AUTHORIZER``: who may reach whom in a direct thread.

One rule, two acts: opening a thread and writing into one. A thread that
already exists stays readable, and a refusal never says whether the target
does not exist, is blocked or is not to be reached.
"""
import uuid

import pytest
from django.contrib.auth import get_user_model
from stapel_core.comm import function, function_registry

from stapel_chat import services
from stapel_chat.authorize import ACTION_ADD, ACTION_OPEN, ACTION_SEND, max_group_participants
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


def yes_word(initiator, target_id, context):
    return "yes"


def one(initiator, target_id, context):
    return 1


def truthy_instance(initiator, target_id, context):
    return object()


async def coroutine_no(initiator, target_id, context):
    return False


async def coroutine_yes(initiator, target_id, context):
    return True


class Policy:
    """A class where a function was meant: calling it builds an instance."""

    def __init__(self, initiator, target_id, context):
        pass


class _AsyncPolicy:
    async def __call__(self, initiator, target_id, context):
        return True


async_instance = _AsyncPolicy()
NOT_A_FUNCTION = 1

#: Everything that is not a plain yes, by name in this module.
NOT_A_YES = [
    "refuse", "broken", "no_verdict", "one", "yes_word", "truthy_instance",
    "coroutine_no", "coroutine_yes", "Policy", "async_instance", "NOT_A_FUNCTION",
]


def yes_and_note(initiator, target_id, context):
    ASKED.append((initiator.pk, target_id, context))
    return True


def not_ben(initiator, target_id, context):
    ASKED.append((initiator.pk, target_id, context))
    return get_user_model().objects.filter(pk=target_id).exclude(username="ben").exists()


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


@pytest.mark.parametrize("authorizer", NOT_A_YES)
def test_only_true_itself_allows(pair, settings, authorizer):  # noqa: F811
    ann, ben = pair
    there = services.create_direct(owner=ann, other_user_id=ben.pk, scope_key="was")
    settings.STAPEL_CHAT = _use(authorizer)
    with pytest.raises(services.SendRefused):
        _direct(ann, ben)
    with pytest.raises(services.SendRefused):
        services.create_group(owner=ann, participant_ids=[ben.pk])
    with pytest.raises(services.SendRefused):
        services.post_message(conversation=there, sender=ann, body="x")
    assert Conversation.objects.count() == 1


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


def test_group_support_and_system_lines_never_ask(pair, settings):  # noqa: F811
    ann, ben = pair
    conv = _direct(ann, ben)
    group = services.create_group(owner=ann, participant_ids=[ben.pk])
    settings.STAPEL_CHAT = _use("refuse")
    services.post_message(conversation=group, sender=ann, body="all")
    support = services.create_support(customer=ann)
    services.post_message(conversation=support, sender=ann, body="help")
    services.post_system_message(conv.pk, "chat.call.ended")
    assert ASKED == []


@pytest.mark.parametrize("config, ids", [
    ({}, []),
    (ON, ["stapel_chat.W009"]),
    ({**ON, "WORKSPACE_BOUNDARY": "required"}, []),
    ({**ON, "WORKSPACE_BOUNDARY": "required",
      "DIRECT_MESSAGE_AUTHORIZER": "stapel_chat.authorize.allow_any"}, ["stapel_chat.W009"]),
    ({**ON, "DIRECT_MESSAGE_AUTHORIZER": f"{__name__}.refuse"}, []),
    ({"DIRECT_MESSAGE_AUTHORIZER": "no.such.thing"}, ["stapel_chat.E023"]),
    ({"DIRECT_MESSAGE_AUTHORIZER": ""}, ["stapel_chat.E023"]),
    *[
        ({"DIRECT_MESSAGE_AUTHORIZER": f"{__name__}.{name}"}, ["stapel_chat.E023"])
        for name in ("coroutine_no", "coroutine_yes", "Policy", "async_instance", "NOT_A_FUNCTION")
    ],
])
def test_the_boot_check(settings, config, ids):
    settings.STAPEL_CHAT = config
    assert [i.id for i in check_direct_message_authorizer(None)] == ids


# ── putting somebody into a group ────────────────────────────────────────


def _group(client, *members):
    return client.post(
        URL, {"kind": "group", "participant_ids": [str(m) for m in members]},
        format="json",
    )


def test_a_refused_member_refuses_the_group(pair, settings, api_client):  # noqa: F811
    from stapel_chat.conftest import _make_user

    ann, ben = pair
    cat = _make_user("cat", "cat@example.com")
    settings.STAPEL_CHAT = _use("not_ben")
    api_client.force_authenticate(user=ann)
    direct = _open(api_client, ben.pk)
    group = _group(api_client, cat.pk, ben.pk)
    assert direct.status_code == group.status_code == 403
    assert direct.json() == group.json()
    assert Conversation.objects.count() == 0

    # Everybody is asked about, whoever is refused; the owner never is.
    asked = ASKED[1:]
    assert {target for _, target, _ in asked} == {str(cat.pk), str(ben.pk)}
    assert {(who, ctx.action, ctx.conversation_id) for who, _, ctx in asked} == {
        (ann.pk, ACTION_ADD, None)
    }
    ASKED.clear()
    assert _group(api_client, cat.pk, str(ann.pk).upper()).status_code == 201
    assert [target for _, target, _ in ASKED] == [str(cat.pk)]


@pytest.mark.parametrize("unknown", [uuid.uuid4(), "not-an-id"])
def test_an_unknown_group_member_answers_what_a_refused_one_does(
    pair, settings, api_client, unknown  # noqa: F811
):
    ann, ben = pair
    api_client.force_authenticate(user=ann)
    missing = _group(api_client, ben.pk, unknown)
    settings.STAPEL_CHAT = _use("refuse")
    refused = _group(api_client, ben.pk)
    assert missing.status_code == refused.status_code == 403
    assert missing.json() == refused.json()
    assert Conversation.objects.count() == 0


def test_one_member_spelled_two_ways_joins_once(pair, api_client):  # noqa: F811
    ann, ben = pair
    api_client.force_authenticate(user=ann)
    made = _group(api_client, ben.pk, str(ben.pk).upper(), ben.pk.hex)
    assert made.status_code == 201
    assert len(made.json()["participants"]) == 2


@pytest.mark.parametrize("spell", [str, lambda pk: str(pk).upper(), lambda pk: pk.hex])
def test_a_direct_thread_with_oneself_is_a_400_however_the_id_is_spelled(
    pair, api_client, spell  # noqa: F811
):
    ann, _ben = pair
    api_client.force_authenticate(user=ann)
    answer = _open(api_client, spell(ann.pk))
    assert answer.status_code == 400
    assert answer.json()["localizable_error"] == "error.400.chat_invalid_direct"
    with pytest.raises(services.SendRefused):
        services.create_direct(owner=ann, other_user_id=spell(ann.pk))
    assert Conversation.objects.count() == 0


def test_three_hundred_members_are_one_lookup_and_one_question_each(
    pair, settings, django_assert_max_num_queries  # noqa: F811
):
    ann, _ben = pair
    users = get_user_model().objects.bulk_create(
        get_user_model()(username=f"m{n}", email=f"m{n}@example.com") for n in range(300)
    )
    settings.STAPEL_CHAT = _use("yes_and_note", MAX_GROUP_PARTICIPANTS=300)
    with django_assert_max_num_queries(12):
        conv = services.create_group(owner=ann, participant_ids=[u.pk for u in users])
    assert conv.participants.count() == 301
    assert len(ASKED) == 300


# ── how many one request may add ─────────────────────────────────────────


def _people(count):
    model = get_user_model()
    return [
        str(u.pk) for u in model.objects.bulk_create(
            model(username=f"g{n}", email=f"g{n}@example.com") for n in range(count)
        )
    ]


@pytest.mark.parametrize("config, cap", [({}, 50), ({"MAX_GROUP_PARTICIPANTS": 3}, 3)])
def test_a_group_takes_the_cap_and_not_one_more(
    pair, settings, api_client, django_assert_num_queries, config, cap  # noqa: F811
):
    ann, _ben = pair
    settings.STAPEL_CHAT = _use("yes_and_note", **config)
    api_client.force_authenticate(user=ann)
    people = _people(cap + 1)

    refused = _group(api_client, *people)
    assert refused.status_code == 400
    assert refused.json()["localizable_error"] == "error.400.chat_too_many_participants"
    assert refused.json()["params"] == {"max": cap}
    assert ASKED == [] and Conversation.objects.count() == 0
    with django_assert_num_queries(0), pytest.raises(services.TooManyParticipants):
        services.create_group(owner=ann, participant_ids=people)

    # Repeats, other spellings and the creator are nobody extra.
    full = people[:cap]
    made = _group(
        api_client, *full, *full, full[0].upper(), ann.pk, str(ann.pk).upper()
    )
    assert made.status_code == 201
    assert len(made.json()["participants"]) == cap + 1
    assert len(ASKED) == cap


def test_unknown_ids_count_too_and_too_many_wins(pair, settings, api_client):  # noqa: F811
    settings.STAPEL_CHAT = _use("yes_and_note", MAX_GROUP_PARTICIPANTS=2)
    api_client.force_authenticate(user=pair[0])
    assert _group(api_client, "a", "b", "c").status_code == 400
    assert _group(api_client, "a", "a", "a").status_code == 403
    assert ASKED == []


@pytest.mark.parametrize("bad", [0, -1, "many", True, None])
def test_a_cap_that_is_no_number_is_an_error_at_boot_and_the_default_at_run_time(
    pair, settings, api_client, bad  # noqa: F811
):
    from stapel_chat.checks import check_max_group_participants

    settings.STAPEL_CHAT = {"MAX_GROUP_PARTICIPANTS": bad}
    assert [i.id for i in check_max_group_participants(None)] == ["stapel_chat.E025"]
    api_client.force_authenticate(user=pair[0])
    served = api_client.get("/chat/api/v1/capabilities")
    assert served.status_code == 200 and served.json()["max_group_participants"] == 50
    people = _people(51)
    assert _group(api_client, *people).status_code == 400
    assert _group(api_client, *people[:50]).status_code == 201


def test_the_cap_is_read_from_the_environment(settings, monkeypatch):
    from stapel_chat.checks import check_max_group_participants
    from stapel_chat.conf import chat_settings

    settings.STAPEL_CHAT = {}
    monkeypatch.setenv("MAX_GROUP_PARTICIPANTS", "7")
    chat_settings.reload()
    assert max_group_participants() == 7
    assert check_max_group_participants(None) == []
    monkeypatch.delenv("MAX_GROUP_PARTICIPANTS")
    chat_settings.reload()
    assert max_group_participants() == 50
