"""When the shared-workspace rule is on, and what boot says about it."""
import pytest

from stapel_chat import boundary, checks, services
from stapel_chat.models import Conversation

HTTP = {
    "FUNCTION_TRANSPORT": "http",
    "FUNCTION_ROUTES": {"workspaces.": "http://workspaces.internal"},
}
WS = "a2f1c7c4-5df0-4b0e-9f0e-3a9d1c6f7b11"


OWN = f"{__name__}._own_rule"


def _own_rule(initiator, target_id, context):
    return True


def _ids(check):
    return [m.id.split(".")[1] for m in check(None)]


def _state():
    return boundary.boundary_on(), _ids(checks.check_workspace_boundary)


@pytest.mark.parametrize("comm, chat, on, ids", [
    # Without the package and without a route nothing changes.
    ({}, {}, False, []),
    ({}, {"WORKSPACE_BOUNDARY": "off"}, False, []),
    ({}, {"WORKSPACE_BOUNDARY": "required"}, True, ["E028"]),
    ({}, {"WORKSPACE_BOUNDARY": "requierd"}, True, ["E027"]),
    # A route to workspaces.
    (HTTP, {}, True, []),
    (HTTP, {"WORKSPACE_BOUNDARY": "off"}, False, ["W015"]),
    (HTTP, {"DIRECT_MESSAGE_AUTHORIZER": "stapel_chat.authorize.allow_any"}, True, ["W018"]),
    (HTTP, {"DIRECT_MESSAGE_AUTHORIZER": "stapel_chat.authorize.allow_any",
            "WORKSPACE_BOUNDARY": "off"}, False, ["W015"]),
    ({"FUNCTION_TRANSPORT": "nats"},
     {"DIRECT_MESSAGE_AUTHORIZER": "stapel_chat.authorize.allow_any",
      "WORKSPACE_BOUNDARY": "required"}, True, ["W018"]),
    ({**HTTP, "FUNCTION_ROUTES": {"profiles.": "http://p"}}, {}, False, []),
    ({**HTTP, "FUNCTION_ROUTES": {"workspaces.check_mandate": "http://w"}}, {}, True, ["E028"]),
    # A rule of the host's own decides direct threads and hides nothing.
    (HTTP, {"DIRECT_MESSAGE_AUTHORIZER": OWN}, True, []),
    (HTTP, {"DIRECT_MESSAGE_AUTHORIZER": OWN, "WORKSPACE_BOUNDARY": "required"}, True, ["W018"]),
    (HTTP, {"DIRECT_MESSAGE_AUTHORIZER": OWN, "WORKSPACE_BOUNDARY": "off"}, False, []),
    ({}, {"DIRECT_MESSAGE_AUTHORIZER": OWN, "WORKSPACE_BOUNDARY": "required"}, True, ["E028"]),
    ({"FUNCTION_TRANSPORT": "nats"}, {"DIRECT_MESSAGE_AUTHORIZER": OWN}, False, ["W014"]),
    # A catch-all route may or may not lead to workspaces.
    ({**HTTP, "FUNCTION_ROUTES": {"": "http://gw"}}, {}, False, ["W014"]),
    # A bus: this process cannot tell.
    ({"FUNCTION_TRANSPORT": "nats"}, {}, False, ["W014"]),
    ({"FUNCTION_TRANSPORT": "nats"}, {"WORKSPACE_BOUNDARY": "off"}, False, []),
    ({"FUNCTION_TRANSPORT": "nats"}, {"WORKSPACE_BOUNDARY": "required"}, True, []),
    # Only kinds in which two people meet.
    ({"FUNCTION_TRANSPORT": "nats"}, {"CHAT_KINDS": ["support"]}, False, []),
])
def test_the_resolved_boundary_and_the_boot_check(settings, comm, chat, on, ids):
    settings.STAPEL_COMM = comm
    settings.STAPEL_CHAT = chat
    assert _state() == (on, ids)


@pytest.mark.usefixtures("workspaces")
def test_the_installed_package_turns_it_on(settings):
    assert _state() == (True, [])
    settings.STAPEL_CHAT = {"WORKSPACE_BOUNDARY": "off"}
    assert _state() == (False, ["W015"])


@pytest.mark.django_db
def test_a_settings_dict_alone_says_nothing(settings, api_client, user, other_user):
    """A service may carry STAPEL_WORKSPACES without the package."""
    settings.STAPEL_WORKSPACES = {"ANY": "thing"}
    assert _state() == (False, [])
    api_client.force_authenticate(user=user)
    made = api_client.post(
        "/chat/api/v1/conversations",
        {"kind": "direct", "participant_ids": [str(other_user.pk)]}, format="json",
    )
    assert made.status_code == 201
    group = services.create_group(owner=user, participant_ids=[other_user.pk])
    services.post_message(conversation=group, sender=other_user, body="hi")
    assert Conversation.objects.count() == 2


def test_the_environment_overrides(monkeypatch):
    monkeypatch.setenv("WORKSPACE_BOUNDARY", "required")
    assert boundary.boundary_on() is True


@pytest.mark.django_db
@pytest.mark.parametrize("comm, chat, served", [
    ({}, {}, False),
    (HTTP, {}, True),
    (HTTP, {"DIRECT_MESSAGE_AUTHORIZER": "stapel_chat.authorize.allow_any"}, True),
    (HTTP, {"DIRECT_MESSAGE_AUTHORIZER": OWN}, True),
    (HTTP, {"WORKSPACE_BOUNDARY": "off"}, False),
    ({"FUNCTION_TRANSPORT": "nats"}, {"WORKSPACE_BOUNDARY": "required"}, True),
])
def test_capabilities_serve_the_resolved_value(settings, api_client, user, comm, chat, served):
    settings.STAPEL_COMM = comm
    settings.STAPEL_CHAT = chat
    api_client.force_authenticate(user=user)
    got = api_client.get("/chat/api/v1/capabilities").json()
    assert got["workspace_boundary"] is served


@pytest.mark.parametrize("comm, chat, ids", [
    ({}, {}, []),
    (HTTP, {}, ["W016"]),
    (HTTP, {"CHAT_KINDS": ["direct"]}, []),
    (HTTP, {"SUPPORT_WORKSPACE_ID": WS}, []),
    (HTTP, {"SUPPORT_WORKSPACE_ID": "ours"}, ["E029"]),
    ({}, {"SUPPORT_WORKSPACE_ID": WS}, ["E029"]),
])
def test_the_support_check(settings, comm, chat, ids):
    settings.STAPEL_COMM = comm
    settings.STAPEL_CHAT = chat
    assert _ids(checks.check_support_workspace) == ids


SUBJECTS = {"SUBJECT_TYPES": {"post": {"function": "posts.cards"}}}
NOTIFY = {"NOTIFICATION_TYPES": {"mention": "chat.mention"}}


def _link(conversation, message):
    return "/x"


@pytest.mark.parametrize("chat, ids", [
    ({}, []),
    (SUBJECTS, []),
    (NOTIFY, []),
    ({**SUBJECTS, **NOTIFY}, ["W017"]),
    ({**SUBJECTS, "DIRECT_MESSAGE_PUSH": True,
      "NOTIFICATION_TYPES": {"direct_message": "chat.direct"}}, ["W017"]),
    ({**SUBJECTS, **NOTIFY, "PUSH_URL_BUILDER": f"{__name__}._link"}, []),
])
def test_the_push_link_check(settings, chat, ids):
    settings.STAPEL_CHAT = chat
    assert _ids(checks.check_push_link_for_subject_rooms) == ids
