"""The attachment link walks the browser's path: session, no scope header.

``href`` is opened by ``<img src>``, ``<audio src>`` and ``<a href>``. The
browser sends the session and never the header a workspace-aware scope
provider reads to pick the active workspace, so for a person in two
workspaces with none preferred the request's scope is empty. The link must
still open for every reader of the conversation, in either workspace, and
stay a 404 for everybody the read gate refuses outside their scope.

``WorkspaceHeaderScope`` mirrors the canonical workspace provider: the
header when the caller is a member of it, else the only workspace they hold,
else nothing (and nothing is visible).
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from stapel_core.django.api.permissions import MandateUnavailable

from stapel_chat import services
from stapel_chat.scope import ScopeProvider
from stapel_chat.subjects import register_subject_type, reset_subject_types

from .test_attachment_urls import VOICE, _send

pytestmark = pytest.mark.django_db

PREFIX = "/chat/api/v1/"
WS_A = "ws-a"
WS_B = "ws-b"
WS_C = "ws-c"
HEADER = "HTTP_X_WORKSPACE_ID"
READ_CAP = "notes.read"


class WorkspaceHeaderScope(ScopeProvider):
    memberships: dict = {}
    caps: set = set()  # {(user id, scope, capability)}
    failing = False

    def _active(self, request) -> str:
        mine = self.memberships.get(str(request.user.pk), set())
        wanted = request.META.get(HEADER, "")
        if wanted:
            return wanted if wanted in mine else ""
        return next(iter(mine)) if len(mine) == 1 else ""

    def resolve(self, request):
        return self._active(request)

    def filter(self, queryset, request):
        active = self._active(request)
        return queryset.filter(scope_key=active) if active else queryset.none()

    def can_operate(self, request, conversation=None):
        return False

    def is_scope_member(self, user, scope_key):
        if self.failing:
            raise MandateUnavailable()
        return scope_key in self.memberships.get(str(user.pk), set())

    def holds_capability(self, user, scope_key, capability):
        return (str(user.pk), scope_key, capability) in self.caps


def _user(name):
    return get_user_model().objects.create_user(
        username=name, email=f"{name}@example.com", password="x"
    )


@pytest.fixture
def world(settings, cdn, user, other_user):
    """alice is in A and B (none preferred); bob in A; carol in B; dave in C."""
    settings.STAPEL_CHAT = {
        "ATTACHMENT_URL_CACHE_S": 0,
        "SCOPE_PROVIDER": "tests.test_attachment_link_scope.WorkspaceHeaderScope",
    }
    carol, dave, erin = _user("carol"), _user("dave"), _user("erin")
    WorkspaceHeaderScope.memberships = {
        str(user.pk): {WS_A, WS_B},
        str(other_user.pk): {WS_A},
        str(carol.pk): {WS_B},
        str(dave.pk): {WS_C},
        str(erin.pk): {WS_B},
    }
    WorkspaceHeaderScope.caps = {(str(user.pk), WS_B, READ_CAP)}
    WorkspaceHeaderScope.failing = False
    reset_subject_types()
    register_subject_type(
        "notes",
        {
            "card_function": "posts.subject_cards",
            "access": {"mode": "staff", "read_capability": READ_CAP},
        },
    )
    notes_b, _ = services.open_subject_room(
        scope_key=WS_B, subject_type="notes", subject_key="1"
    )
    in_a = services.create_direct(owner=user, other_user_id=other_user.id, scope_key=WS_A)
    in_b = services.create_direct(owner=user, other_user_id=carol.id, scope_key=WS_B)
    room_b = services.create_room(scope_key=WS_B, title="general", creator=carol)
    links = {
        name: (conv, _send(conv, sender, VOICE))
        for name, conv, sender in (
            ("in_a", in_a, other_user),
            ("in_b", in_b, carol),
            ("room_b", room_b, carol),
            ("notes_b", notes_b, user),
        )
    }
    cdn.calls.clear()
    yield {
        "alice": user, "bob": other_user, "carol": carol, "dave": dave,
        "erin": erin, "links": links,
    }
    WorkspaceHeaderScope.memberships = {}
    WorkspaceHeaderScope.caps = set()
    WorkspaceHeaderScope.failing = False
    reset_subject_types()


def _href(world, name):
    conv, msg = world["links"][name]
    return f"{PREFIX}conversations/{conv.id}/messages/{msg.id}/attachments/0"


def _browser(user):
    """A session and nothing else — what an <img>/<audio>/<a> request carries."""
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def test_the_setup_reproduces_the_empty_scope(world):
    """Did the test see the subject: without the header alice's scoped doors
    find neither thread, so the link below is not passing by accident."""
    client = _browser(world["alice"])
    for name in ("in_a", "in_b", "room_b"):
        conv, _ = world["links"][name]
        assert client.get(f"{PREFIX}conversations/{conv.id}").status_code == 404


@pytest.mark.parametrize("name", ["in_a", "in_b", "room_b"])
def test_a_reader_in_two_workspaces_opens_the_link_without_the_header(cdn, world, name):
    response = _browser(world["alice"]).get(_href(world, name))
    assert response.status_code == 302, response.content
    assert "/signed/" in response["Location"]
    assert response["Cache-Control"] == "private, no-store"
    assert cdn.calls


@pytest.mark.parametrize("name", ["in_a", "in_b", "room_b"])
def test_the_header_naming_the_other_workspace_does_not_close_the_link(world, name):
    for ws in (WS_A, WS_B):
        response = _browser(world["alice"]).get(_href(world, name), **{HEADER: ws})
        assert response.status_code == 302, (ws, response.content)


def test_a_single_workspace_participant_still_opens_it(world):
    assert _browser(world["bob"]).get(_href(world, "in_a")).status_code == 302
    assert _browser(world["carol"]).get(_href(world, "in_b")).status_code == 302


@pytest.mark.parametrize("name", ["in_a", "in_b", "room_b"])
def test_a_stranger_from_another_workspace_gets_404(cdn, world, name):
    response = _browser(world["dave"]).get(_href(world, name))
    assert response.status_code == 404
    assert response.json()["localizable_error"] == "error.404.chat_conversation_not_found"
    assert cdn.calls == []


def test_a_participant_of_another_workspace_thread_gets_404(cdn, world):
    """bob reads in A; the B thread and B room are not his, and his scope is A."""
    for name in ("in_b", "room_b"):
        response = _browser(world["bob"]).get(_href(world, name))
        assert response.status_code == 404, name
    assert cdn.calls == []


def test_a_non_participant_in_the_same_scope_keeps_its_answer(cdn, world):
    """Inside the caller's own scope nothing changes: the read gate's 403."""
    response = _browser(world["erin"]).get(_href(world, "in_b"))
    assert response.status_code == 403
    assert response.json()["localizable_error"] == "error.403.chat_not_participant"
    assert cdn.calls == []


def test_leaving_the_workspace_closes_the_room_link(cdn, world):
    """A room is read through scope membership, asked on every open."""
    WorkspaceHeaderScope.memberships[str(world["alice"].pk)] = {WS_A}
    response = _browser(world["alice"]).get(_href(world, "room_b"))
    assert response.status_code == 404
    assert cdn.calls == []


def test_a_cleared_message_stays_closed_across_workspaces(cdn, world):
    conv, _ = world["links"]["in_b"]
    services.clear_conversation(conversation=conv, user=world["alice"])
    response = _browser(world["alice"]).get(_href(world, "in_b"))
    assert response.status_code == 404
    assert cdn.calls == []


def test_a_participant_removed_from_the_workspace_loses_the_thread_link(cdn, world):
    """The explicit thread's row outlives the workspace; the link does not."""
    alice = world["alice"]
    WorkspaceHeaderScope.memberships[str(alice.pk)] = {WS_A}
    conv, _ = world["links"]["in_b"]
    client = _browser(alice)
    assert client.get(f"{PREFIX}conversations/{conv.id}").status_code == 404
    response = client.get(_href(world, "in_b"))
    assert response.status_code == 404
    assert response.json()["localizable_error"] == "error.404.chat_conversation_not_found"
    assert client.get(_href(world, "in_a")).status_code == 302
    assert cdn.calls


def test_a_provider_that_cannot_answer_is_404_outside_the_scope(cdn, world):
    """bob reads in A; asked about the B room while the provider is down."""
    WorkspaceHeaderScope.failing = True
    for name in ("room_b", "in_b"):
        response = _browser(world["bob"]).get(_href(world, name))
        assert response.status_code == 404, name
        assert response.json()["localizable_error"] == (
            "error.404.chat_conversation_not_found"
        )
    response = _browser(world["alice"]).get(_href(world, "in_b"))
    assert response.status_code == 404
    assert cdn.calls == []


def test_a_provider_that_cannot_answer_keeps_its_503_inside_the_scope(world):
    WorkspaceHeaderScope.failing = True
    response = _browser(world["carol"]).get(_href(world, "room_b"))
    assert response.status_code == 503


def test_a_tombstone_stays_closed_across_workspaces(cdn, world):
    _, msg = world["links"]["in_b"]
    services.delete_message(message=msg, actor=world["carol"])
    response = _browser(world["alice"]).get(_href(world, "in_b"))
    assert response.status_code == 404
    assert response.json()["localizable_error"] == "error.404.chat_attachment_not_found"
    assert cdn.calls == []


def test_a_hidden_message_stays_closed_across_workspaces(cdn, world):
    _, msg = world["links"]["in_b"]
    services.hide_message(message=msg)
    response = _browser(world["alice"]).get(_href(world, "in_b"))
    assert response.status_code == 404
    assert response.json()["localizable_error"] == "error.404.chat_attachment_not_found"
    assert cdn.calls == []
    assert _browser(world["carol"]).get(_href(world, "in_b")).status_code == 302


def test_a_restricted_room_in_another_workspace_admits_by_its_policy(cdn, world):
    """alice holds the read capability in B: the link opens without the header.
    erin is a B member without it, dave is in C: both 404."""
    assert _browser(world["alice"]).get(_href(world, "notes_b")).status_code == 302
    cdn.calls.clear()
    for who in ("erin", "dave", "bob"):
        response = _browser(world[who]).get(_href(world, "notes_b"))
        assert response.status_code == 404, who
        assert response.json()["localizable_error"] == (
            "error.404.chat_conversation_not_found"
        ), who
    assert cdn.calls == []
