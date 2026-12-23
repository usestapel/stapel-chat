"""People in and out of one workspace, against the real stapel-workspaces."""
import pytest
from django.utils import timezone

from stapel_chat.boundary import CHECK_MEMBERSHIPS, USER_WORKSPACES
from stapel_chat.conftest import _make_user

URL = "/chat/api/v1/conversations"
BOUNDARY = "error.403.chat_workspace_boundary"
UNAVAILABLE = "error.503.chat_workspaces_unavailable"

#: Everybody who shares no active workspace with "me".
OUTSIDERS = ["foreign", "nobody", "pending", "suspended"]


def join(workspace, user, **fields):
    from stapel_workspaces.models import WorkspaceMember

    return WorkspaceMember.objects.create(
        workspace=workspace, user=user, **{"accepted_at": timezone.now(), **fields}
    )


def suspend(user, on=True):
    from stapel_workspaces.models import WorkspaceMember

    WorkspaceMember.objects.filter(user=user).update(
        suspended_at=timezone.now() if on else None
    )


def silence_workspaces():
    """Both membership questions fail from now on (until the test ends)."""
    from stapel_core.comm import function_registry

    def down(payload):
        raise RuntimeError("workspaces is down")

    for name in (USER_WORKSPACES, CHECK_MEMBERSHIPS):
        function_registry._providers[name] = down


@pytest.fixture
def people(db):
    from stapel_workspaces.models import Workspace

    found = {
        n: _make_user(n, f"{n}@example.com") for n in ["me", "mate", "gone", *OUTSIDERS]
    }
    ours = Workspace.objects.create(name="A", slug="a", owner=found["me"])
    theirs = Workspace.objects.create(name="B", slug="b", owner=found["foreign"])
    join(ours, found["me"], role="owner")
    join(ours, found["mate"])
    join(ours, found["gone"])
    join(ours, found["pending"], accepted_at=None)
    join(ours, found["suspended"], suspended_at=timezone.now())
    join(theirs, found["foreign"], role="owner")
    found.update(ours=ours, theirs=theirs)
    return found


def as_user(client, user):
    client.force_authenticate(user=user)
    return client


def create(client, kind, *users, **extra):
    ids = [str(getattr(u, "pk", u)) for u in users]
    return client.post(
        URL, {"kind": kind, "participant_ids": ids, **extra}, format="json"
    )


def refused(answer, key=BOUNDARY, status=403):
    assert answer.status_code == status, answer.content
    assert answer.json()["localizable_error"] == key
