"""A participant row is not the right to a direct thread or a group.

The three points where one could be taken for it: the socket's admission, a
write, and the inbox fan-out. Each is asked about somebody whose row stays while
their right went, by the workspace boundary or by the host's own scope.
"""
import pytest

from stapel_chat import consumers, realtime, services
from stapel_chat.models import ConversationParticipant
from stapel_chat.scope import DefaultScopeProvider

from .space import suspend
from .test_transport_parity import _world

pytestmark = [
    pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("workspaces"),
]


class Tenants(DefaultScopeProvider):
    """Conversations of the tenants a user is in, by user alone."""

    left: set = set()

    def resolve(self, request):
        return ""

    def filter(self, queryset, request):
        return queryset.none() if request.user.username in self.left else queryset

    def is_scope_member(self, user, scope_key):
        return user.username not in self.left


REQUIRED = {"WORKSPACE_BOUNDARY": "required"}
AUTO = {"WORKSPACE_BOUNDARY": "auto", "SCOPE_PROVIDER": f"{__name__}.Tenants"}


@pytest.fixture(autouse=True)
def nobody_left():
    Tenants.left = set()


@pytest.fixture
def inbox(monkeypatch):
    sent = []
    monkeypatch.setattr(realtime, "_signal", lambda s, t, p: sent.append((s, t)))
    return sent


def _departed(kind, mode, settings, *, workspace=True):
    """"gone" keeps the row and loses the workspace, and under AUTO the host's
    scope with it; ``workspace=False``: the scope alone."""
    settings.STAPEL_CHAT = mode
    world = _world(kind, settings)
    if workspace:
        suspend(world["gone"])
    if mode is AUTO:
        Tenants.left = {"gone"}
    return world


def _told(inbox, user):
    return (realtime.user_stream(user.pk), realtime.SIGNAL_INBOX) in inbox


@pytest.mark.parametrize("mode", [REQUIRED, AUTO], ids=["required", "auto"])
def test_group_socket(mode, settings):
    world = _departed("group", mode, settings)
    services.post_message(conversation=world["conv"], sender=world["me"], body="late")
    assert consumers._is_participant(world["conv"].pk, world["me"].pk)
    assert not consumers._is_participant(world["conv"].pk, world["gone"].pk)


def test_direct_socket_asks_the_scope(settings):
    world = _departed("direct", AUTO, settings)
    assert consumers._is_participant(world["conv"].pk, world["me"].pk)
    assert not consumers._is_participant(world["conv"].pk, world["gone"].pk)


def test_direct_socket_keeps_the_history_past_the_boundary(settings):
    """By rule: an existing direct thread is read and not written."""
    world = _departed("direct", REQUIRED, settings)
    assert consumers._is_participant(world["conv"].pk, world["gone"].pk)


@pytest.mark.parametrize("mode", [REQUIRED, AUTO], ids=["required", "auto"])
@pytest.mark.parametrize("kind", ["direct", "group"])
def test_posting(kind, mode, settings):
    world = _departed(kind, mode, settings)
    refused = consumers._do_send(world["conv"].pk, world["gone"].pk, {"body": "late"})
    assert refused["code"] == consumers.ERROR_WORKSPACE_BOUNDARY
    assert list(world["conv"].messages.values_list("body", flat=True)) == ["before"]


@pytest.mark.parametrize("mode", [REQUIRED, AUTO], ids=["required", "auto"])
@pytest.mark.parametrize("kind", ["direct", "group"])
def test_inbox(kind, mode, settings, inbox):
    """A system line: nobody else can write into the direct thread."""
    world = _departed(kind, mode, settings)
    inbox.clear()
    services.post_system_message(world["conv"].pk, "chat.call.ended")
    assert not _told(inbox, world["gone"])
    assert _told(inbox, world["me"]) is (kind == "group")


@pytest.mark.parametrize("kind", ["direct", "group"])
def test_inbox_asks_the_scope_where_the_workspace_is_still_shared(kind, settings, inbox):
    world = _departed(kind, AUTO, settings, workspace=False)
    inbox.clear()
    services.post_message(conversation=world["conv"], sender=world["me"], body="late")
    assert _told(inbox, world["me"]) and not _told(inbox, world["gone"])
    assert ConversationParticipant.objects.filter(user=world["gone"]).exists()


def test_inbox_goes_to_nobody_while_the_scope_cannot_answer(settings, inbox, monkeypatch):
    world = _departed("direct", AUTO, settings, workspace=False)
    inbox.clear()

    def down(self, queryset, request):
        raise RuntimeError("no answer")

    monkeypatch.setattr(Tenants, "filter", down)
    services.post_message(conversation=world["conv"], sender=world["me"], body="kept")
    assert inbox == [] and world["conv"].messages.filter(body="kept").exists()


@pytest.mark.parametrize("kind", ["direct", "group"])
def test_inbox_of_people_still_inside(kind, settings, inbox):
    settings.STAPEL_CHAT = AUTO
    world = _world(kind, settings)
    inbox.clear()
    services.post_message(conversation=world["conv"], sender=world["me"], body="hello")
    services.post_system_message(world["conv"].pk, "chat.call.ended")
    for name in ("me", "gone"):
        assert inbox.count((realtime.user_stream(world[name].pk), realtime.SIGNAL_INBOX)) == 2
