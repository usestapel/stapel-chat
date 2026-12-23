"""Nobody reaches a second person across workspaces, at the defaults.

``boundary.DOORS`` lists every place a second person appears. ``DOOR_TESTS``
names the test that holds each one, so a door without a test fails here, and a
new way of writing a participant row fails until somebody says which door it
goes through.
"""
import ast
import uuid
from pathlib import Path

import pytest

from stapel_chat import boundary, services
from stapel_chat.models import Conversation, ConversationParticipant, Message

from .space import (  # noqa: F401 — `people` is a fixture
    OUTSIDERS,
    UNAVAILABLE,
    URL,
    as_user,
    create,
    join,
    people,
    refused,
    silence_workspaces,
    suspend,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workspaces")]

ROOT = Path(__file__).resolve().parent.parent
MENTIONS = {"NOTIFICATION_TYPES": {"mention": "chat.mention", "reply": "chat.reply"}}

DOOR_TESTS = {
    boundary.DIRECT_OPEN: "test_a_direct_thread_needs_a_shared_workspace",
    boundary.DIRECT_WRITE: "test_an_existing_direct_thread_is_read_and_not_written",
    boundary.GROUP_CREATE: "test_a_group_needs_a_shared_workspace_with_each_member",
    boundary.GROUP_MEMBERS: "test_a_group_member_outside_does_not_write",
    boundary.MENTION: "test_a_mention_in_a_room_reaches_only_a_shared_workspace",
    boundary.PRESENCE: "test_presence_is_told_only_within_a_shared_workspace",
    boundary.SUPPORT_OPERATE: "test_support_is_operated_by_its_workspace_only",
}

#: Function -> the door it goes through, for every function that writes a
#: participant row; "" where no second person appears.
ROW_WRITERS = {
    "services.create_direct": boundary.DIRECT_OPEN,
    "services.create_group": boundary.GROUP_CREATE,
    "services.create_support": "",  # the customer alone
    "services.create_room": "",  # the creator alone
    "services.open_subject_room": "",  # the creator alone
    "services.room_participant": "",  # the reader's own row
    "services._join_scope_rooms": "",  # the reader's own rows
    "services.assign_operator": boundary.SUPPORT_OPERATE,
}


def _calls(module: Path):
    """``(enclosing function, call)`` for every call in a module."""
    tree = ast.parse(module.read_text(encoding="utf-8"))
    for func in ast.walk(tree):
        if isinstance(func, ast.FunctionDef):
            for node in ast.walk(func):
                if isinstance(node, ast.Call):
                    yield func.name, node


def _sources():
    return [p for p in sorted(ROOT.glob("*.py")) if p.name != "conftest.py"]


# ── the registry ─────────────────────────────────────────────────────────


def test_every_door_has_a_test():
    assert set(DOOR_TESTS) == set(boundary.DOORS)
    missing = [name for name in DOOR_TESTS.values() if name not in globals()]
    assert missing == []


def test_every_writer_of_a_participant_row_names_its_door():
    writes = {"create", "bulk_create", "get_or_create", "update_or_create"}
    found = set()
    for module in _sources():
        for func, call in _calls(module):
            target = call.func
            if (
                isinstance(target, ast.Attribute) and target.attr in writes
                and ast.unparse(target.value) == "ConversationParticipant.objects"
            ):
                found.add(f"{module.stem}.{func}")
    assert found == set(ROW_WRITERS)
    assert set(ROW_WRITERS.values()) - {""} <= set(boundary.DOORS)


def test_every_door_is_asked_somewhere_and_no_unlisted_one():
    text = "\n".join(p.read_text(encoding="utf-8") for p in _sources() if p.stem != "boundary")
    names = {
        name for name in dir(boundary)
        if isinstance(getattr(boundary, name), str) and getattr(boundary, name) in boundary.DOORS
    }
    asked = {name for name in names if f"boundary.{name}" in text}
    # Support asks about one workspace, not about a pair.
    assert names - asked == {"SUPPORT_OPERATE"}
    assert "boundary.not_support(" in text
    with pytest.raises(LookupError):
        boundary.outside("somewhere", 1, [2])


def test_every_journal_write_carries_its_readers():
    """No position in the journal without an answer to who it reaches."""
    allocations = [
        (func, len(call.args)) for func, call in _calls(ROOT / "services.py")
        if ast.unparse(call.func) == "_allocate_seq"
    ]
    assert len(allocations) >= 5 and all(count == 2 for _f, count in allocations)
    own = {
        func for func, call in _calls(ROOT / "services.py")
        if ast.unparse(call.func) == "cutoff.store"
    }
    assert own == {"_allocate_seq", "erase_user_messages"}


# ── direct threads ───────────────────────────────────────────────────────


@pytest.mark.parametrize("who", OUTSIDERS)
def test_a_direct_thread_needs_a_shared_workspace(people, api_client, who):  # noqa: F811
    me = as_user(api_client, people["me"])
    refused(create(me, "direct", people[who]))
    assert Conversation.objects.count() == 0
    assert create(me, "direct", people["mate"]).status_code == 201


def test_an_unknown_person_reads_as_somebody_of_another_workspace(people, api_client):  # noqa: F811
    me = as_user(api_client, people["me"])
    foreign = create(me, "direct", people["foreign"])
    unknown = create(me, "direct", uuid.uuid4())
    assert foreign.json() == unknown.json()
    assert create(me, "group", uuid.uuid4()).json() == foreign.json()


def test_an_existing_direct_thread_is_read_and_not_written(people, api_client):  # noqa: F811
    me, gone = people["me"], people["gone"]
    conv = services.create_direct(owner=me, other_user_id=gone.pk)
    msg = services.post_message(conversation=conv, sender=me, body="before")
    suspend(gone)
    for user in (me, gone):
        client = as_user(api_client, user)
        refused(client.post(f"{URL}/{conv.pk}/messages", {"body": "after"}, format="json"))
        page = client.get(f"{URL}/{conv.pk}/messages").json()["items"]
        assert [m["body"] for m in page] == ["before"]
        assert client.get(f"{URL}/{conv.pk}").status_code == 200
    client = as_user(api_client, me)
    refused(client.patch(f"{URL}/{conv.pk}/messages/{msg.pk}", {"body": "x"}, format="json"))
    # The pair's thread is returned, not a second one, and nothing is asked.
    silence_workspaces()
    again = create(client, "direct", gone)
    assert (again.status_code, again.json()["id"]) == (201, str(conv.pk))


def test_typing_and_receipts_stop_with_the_shared_workspace(people, monkeypatch):  # noqa: F811
    from stapel_chat import realtime

    told = []
    monkeypatch.setattr(realtime, "_signal", lambda s, t, p: told.append(t))
    me, gone = people["me"], people["gone"]
    conv = services.create_direct(owner=me, other_user_id=gone.pk)
    services.post_message(conversation=conv, sender=me, body="before")
    told.clear()
    suspend(gone)
    services.announce_activity(conversation=conv, user=gone, state="typing")
    assert services.mark_read(conversation=conv, user=gone, upto_seq=1)
    assert told == []
    # Nor does the marker show over REST: it stays at their own last message.
    state = services.presence_for([conv], viewer=me)[str(gone.pk)]
    assert state["seen_through"] == {conv.pk: 0}


# ── groups ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("who", OUTSIDERS)
def test_a_group_needs_a_shared_workspace_with_each_member(people, api_client, who):  # noqa: F811
    me = as_user(api_client, people["me"])
    refused(create(me, "group", people["mate"], people[who]))
    assert Conversation.objects.count() == 0
    made = create(me, "group", people["mate"])
    assert made.status_code == 201
    assert Conversation.objects.get().owner == people["me"]


def test_a_group_member_outside_does_not_write(people, api_client):  # noqa: F811
    me, mate, gone = people["me"], people["mate"], people["gone"]
    conv = services.create_group(owner=me, participant_ids=[mate.pk, gone.pk])
    mine = services.post_message(conversation=conv, sender=gone, body="mine")
    suspend(gone)
    client = as_user(api_client, gone)
    messages = f"{URL}/{conv.pk}/messages"
    refused(client.post(messages, {"body": "x"}, format="json"))
    refused(client.patch(f"{messages}/{mine.pk}", {"body": "x"}, format="json"))
    refused(client.delete(f"{messages}/{mine.pk}"))
    assert Message.objects.count() == 1
    # Everybody else goes on, the two of them included who did not create it.
    client = as_user(api_client, mate)
    assert client.post(messages, {"body": "x"}, format="json").status_code == 201


def test_a_member_of_two_workspaces_joins_both_groups(people, api_client):  # noqa: F811
    """The anchor is the owner: two members need not share a workspace."""
    join(people["theirs"], people["me"])
    me = as_user(api_client, people["me"])
    made = create(me, "group", people["mate"], people["foreign"])
    assert made.status_code == 201
    conv = Conversation.objects.get()
    for name in ("mate", "foreign"):
        services.post_message(conversation=conv, sender=people[name], body=name)


# ── mentions ─────────────────────────────────────────────────────────────


@pytest.fixture
def notified(settings, monkeypatch):
    from stapel_core.notifications import publish

    settings.STAPEL_CHAT = MENTIONS
    told = []
    monkeypatch.setattr(
        publish, "request_notification", lambda *a, **kw: told.append(kw["user_id"])
    )
    return told


@pytest.mark.parametrize("who", OUTSIDERS)
@pytest.mark.django_db(transaction=True)
def test_a_mention_in_a_room_reaches_only_a_shared_workspace(
    people, notified, who  # noqa: F811
):
    room = services.create_room(scope_key="", creator=people["me"])
    msg = services.post_message(
        conversation=room, sender=people["me"], body="hi",
        mention_ids=[people["mate"].pk, people[who].pk],
    )
    assert notified == [str(people["mate"].pk)]
    # Nothing else tells them, and the message says nothing about them.
    assert not ConversationParticipant.objects.filter(user=people[who]).exists()
    from stapel_chat.realtime import message_payload

    assert str(people[who].pk) not in str(message_payload(msg))
    assert not any("mention" in key for key in message_payload(msg))


@pytest.mark.django_db(transaction=True)
def test_a_reply_in_a_room_notifies_only_a_shared_workspace(people, notified):  # noqa: F811
    room = services.create_room(scope_key="", creator=people["me"])
    theirs = services.post_message(conversation=room, sender=people["foreign"], body="q")
    services.post_message(conversation=room, sender=people["me"], body="a", reply_to=theirs)
    assert notified == []


@pytest.mark.django_db(transaction=True)
def test_an_unanswered_mention_is_sent_and_notifies_nobody(people, notified):  # noqa: F811
    room = services.create_room(scope_key="", creator=people["me"])
    silence_workspaces()
    services.post_message(
        conversation=room, sender=people["me"], body="hi", mention_ids=[people["mate"].pk]
    )
    assert Message.objects.count() == 1
    assert notified == []


def test_no_endpoint_suggests_people():
    """A list of people to mention or to write to would be a door of its own."""
    from stapel_chat.urls_v1 import urlpatterns

    routes = [str(p.pattern) for p in urlpatterns]
    assert not [
        r for r in routes
        if any(w in r for w in ("people", "user", "member", "participant", "suggest", "mention"))
    ]


# ── presence ─────────────────────────────────────────────────────────────


def test_presence_is_told_only_within_a_shared_workspace(people, monkeypatch):  # noqa: F811
    from stapel_chat import presence, realtime

    told = []
    monkeypatch.setattr(
        realtime, "broadcast_presence", lambda cid, uid, **kw: told.append(cid)
    )
    me, mate, gone = people["me"], people["mate"], people["gone"]
    near = services.create_direct(owner=me, other_user_id=mate.pk)
    direct = services.create_direct(owner=me, other_user_id=gone.pk)
    group = services.create_group(owner=me, participant_ids=[gone.pk])
    presence.on_connect(me.pk)
    assert set(told) == {near.pk, direct.pk, group.pk}
    told.clear()
    suspend(gone)
    presence.announce(me.pk, online=True)
    assert told == [near.pk]
    for viewer, sees in ((mate, True), (gone, False)):
        page = [near if sees else group]
        assert services.presence_for(page, viewer=viewer)[str(me.pk)]["online"] is sees


# ── support ──────────────────────────────────────────────────────────────


def _assign(client, conv):
    return client.post(f"/chat/api/v1/support/conversations/{conv.pk}/assign")


def test_support_is_operated_by_its_workspace_only(people, api_client, settings):  # noqa: F811
    settings.STAPEL_CHAT = {"SUPPORT_WORKSPACE_ID": str(people["ours"].pk)}
    conv = services.create_support(customer=people["nobody"])
    for name in OUTSIDERS:
        client = as_user(api_client, people[name])
        refused(_assign(client, conv), "error.403.chat_not_operator")
        assert client.get("/chat/api/v1/support/queue").status_code == 403
    client = as_user(api_client, people["mate"])
    assert client.get("/chat/api/v1/support/queue").status_code == 200
    assert _assign(client, conv).status_code == 200


def test_support_unset_takes_customers_and_no_operator(people, api_client):  # noqa: F811
    client = as_user(api_client, people["nobody"])
    made = create(client, "support", people["foreign"])
    assert made.status_code == 201
    # The customer cannot bring anybody along.
    assert [p["user_id"] for p in made.json()["participants"]] == [str(people["nobody"].pk)]
    conv = Conversation.objects.get()
    said = client.post(f"{URL}/{conv.pk}/messages", {"body": "help"}, format="json")
    assert said.status_code == 201
    for name in ("me", "mate", "foreign"):
        client = as_user(api_client, people[name])
        refused(_assign(client, conv), "error.403.chat_not_operator")


def test_support_takes_the_customer_while_workspaces_is_down(
    people, api_client, settings  # noqa: F811
):
    settings.STAPEL_CHAT = {"SUPPORT_WORKSPACE_ID": str(people["ours"].pk)}
    conv = services.create_support(customer=people["nobody"])
    services.assign_operator(conversation=conv, operator=people["mate"])
    silence_workspaces()
    client = as_user(api_client, people["nobody"])
    assert create(client, "support").status_code == 201
    said = client.post(f"{URL}/{conv.pk}/messages", {"body": "help"}, format="json")
    assert said.status_code == 201
    client = as_user(api_client, people["mate"])
    assert _assign(client, conv).status_code == 503
    assert client.get("/chat/api/v1/support/queue").status_code == 503


# ── nobody answers ───────────────────────────────────────────────────────


def test_no_answer_is_a_retryable_503_at_every_other_door(people, api_client):  # noqa: F811
    me, mate = people["me"], people["mate"]
    direct = services.create_direct(owner=me, other_user_id=mate.pk)
    group = services.create_group(owner=me, participant_ids=[mate.pk])
    msg = services.post_message(conversation=group, sender=me, body="before")
    silence_workspaces()
    client = as_user(api_client, me)
    where = f"{URL}/{group.pk}/messages/{msg.pk}"
    for answer in (
        create(client, "direct", people["gone"]),
        create(client, "group", mate),
        client.post(f"{URL}/{direct.pk}/messages", {"body": "x"}, format="json"),
        client.post(f"{URL}/{group.pk}/messages", {"body": "x"}, format="json"),
        client.patch(where, {"body": "x"}, format="json"),
        client.delete(where),
    ):
        refused(answer, UNAVAILABLE, 503)
    assert Message.objects.count() == 1


@pytest.mark.parametrize("answer", [
    None, {}, {"workspaces": None}, {"workspaces": ["a"]}, {"workspaces": [{"name": "A"}]},
])
def test_an_answer_of_another_shape_is_no_answer(people, answer):  # noqa: F811
    from stapel_core.comm import function_registry

    function_registry._providers[boundary.USER_WORKSPACES] = lambda payload: answer
    with pytest.raises(boundary.WorkspaceCheckUnavailable):
        services.create_direct(owner=people["me"], other_user_id=people["mate"].pk)


@pytest.mark.parametrize("results", [None, [], [{"user_id": "x", "is_member": True}]])
def test_a_membership_answer_that_leaves_somebody_out_is_no_answer(people, results):  # noqa: F811
    from stapel_core.comm import function_registry

    function_registry._providers[boundary.CHECK_MEMBERSHIPS] = lambda p: {"results": results}
    with pytest.raises(boundary.WorkspaceCheckUnavailable):
        services.create_direct(owner=people["me"], other_user_id=people["mate"].pk)


def test_a_question_that_runs_out_of_time_is_no_answer(people, monkeypatch):  # noqa: F811
    clock = iter([0.0, 0.1, 99.0, 99.0])
    monkeypatch.setattr(boundary, "_now", lambda: next(clock))
    with pytest.raises(boundary.WorkspaceCheckUnavailable):
        services.create_direct(owner=people["me"], other_user_id=people["mate"].pk)


def test_what_a_group_message_costs(people, monkeypatch):  # noqa: F811
    """One question about everybody: the owner's workspaces, then one call per
    workspace until everybody is found. Not one per participant."""
    asked = []
    real = boundary._ask
    monkeypatch.setattr(
        boundary, "_ask", lambda name, *a: asked.append(name) or real(name, *a)
    )
    group = services.create_group(
        owner=people["me"], participant_ids=[people["mate"].pk, people["gone"].pk]
    )
    asked.clear()
    services.post_message(conversation=group, sender=people["mate"], body="hi")
    assert asked == [boundary.USER_WORKSPACES, boundary.CHECK_MEMBERSHIPS]


# ── whose decision it is ─────────────────────────────────────────────────


def _everybody(initiator, target_id, context):
    return True


@pytest.mark.parametrize("config", [
    {"DIRECT_MESSAGE_AUTHORIZER": "stapel_chat.authorize.allow_any"},
    {"DIRECT_MESSAGE_AUTHORIZER": "stapel_chat.tests.test_workspace_boundary._everybody"},
    {"WORKSPACE_BOUNDARY": "off"},
])
@pytest.mark.django_db(transaction=True)
def test_the_host_may_decide_otherwise(people, api_client, settings, notified, config):  # noqa: F811
    settings.STAPEL_CHAT = {**MENTIONS, **config}
    silence_workspaces()  # nobody is asked
    me, foreign = people["me"], people["foreign"]
    client = as_user(api_client, me)
    assert create(client, "direct", foreign).status_code == 201
    made = create(client, "group", foreign)
    assert made.status_code == 201
    group = Conversation.objects.get(kind="group")
    for user in (me, foreign):
        services.post_message(conversation=group, sender=user, body="hi")
    room = services.create_room(scope_key="", creator=me)
    services.post_message(conversation=room, sender=me, body="hi", mention_ids=[foreign.pk])
    assert notified == [str(foreign.pk)]
    assert not ConversationParticipant.objects.filter(cut_seq__isnull=False).exists()


def test_a_host_s_own_rule_keeps_its_own_refusal(people, api_client, settings):  # noqa: F811
    settings.STAPEL_CHAT = {
        "DIRECT_MESSAGE_AUTHORIZER": "stapel_chat.tests.test_workspace_boundary._nobody"
    }
    client = as_user(api_client, people["me"])
    refused(create(client, "direct", people["mate"]), "error.403.chat_send_refused")


def _nobody(initiator, target_id, context):
    return False


def test_a_host_s_rule_may_build_on_the_shipped_one(people, api_client, settings):  # noqa: F811
    settings.STAPEL_CHAT = {
        "DIRECT_MESSAGE_AUTHORIZER": "stapel_chat.tests.test_workspace_boundary._mine"
    }
    client = as_user(api_client, people["me"])
    refused(create(client, "direct", people["foreign"]), "error.403.chat_send_refused")
    assert create(client, "direct", people["mate"]).status_code == 201
    silence_workspaces()
    refused(create(client, "direct", people["gone"]), UNAVAILABLE, 503)


def _mine(initiator, target_id, context):
    from stapel_chat.authorize import shared_workspace

    return shared_workspace(initiator, target_id, context)
