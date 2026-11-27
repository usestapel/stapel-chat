"""Rooms (membership=scope): the whole scope reads and writes, rows are lazy."""
import pytest

from stapel_chat import services
from stapel_chat.consumers import _is_participant
from stapel_chat.models import Conversation, ConversationParticipant, Membership
from stapel_chat.scope import ScopeProvider
from stapel_chat.subjects import register_subject_type, reset_subject_types

SCOPE = "ws-1"
URL = "/chat/api/v1/conversations"


class RoomScope(ScopeProvider):
    """One workspace; membership and room authority from class-level sets."""

    members: set = set()
    managers: set = set()

    def resolve(self, request):
        return SCOPE

    def filter(self, queryset, request):
        return queryset.filter(scope_key=SCOPE)

    def can_operate(self, request, conversation=None):
        return False

    def is_scope_member(self, user, scope_key):
        return scope_key == SCOPE and str(user.pk) in self.members

    def can_manage_rooms(self, request, scope_key):
        return str(request.user.pk) in self.managers


@pytest.fixture
def third_user(db):
    from django.contrib.auth import get_user_model

    return get_user_model().objects.create_user(
        username="carol", email="carol@example.com", password="x"
    )


@pytest.fixture(autouse=True)
def room_scope(settings, user, other_user):
    settings.STAPEL_CHAT = {"SCOPE_PROVIDER": "tests.test_rooms.RoomScope"}
    RoomScope.members = {str(user.pk), str(other_user.pk)}
    RoomScope.managers = {str(user.pk)}
    reset_subject_types()
    register_subject_type("post", {"card_function": "posts.subject_cards"})
    yield
    reset_subject_types()


def _client(user):
    from rest_framework.test import APIClient

    client = APIClient()
    client.force_authenticate(user=user)
    return client


@pytest.mark.django_db
class TestCreateRoom:
    def test_manager_creates_titled_room(self, user):
        r = _client(user).post(
            URL, {"kind": "group", "membership": "scope", "title": "Дороги"},
            format="json",
        )
        assert r.status_code == 201
        body = r.json()
        assert body["membership"] == "scope"
        assert body["title"] == "Дороги"
        assert body["scope_key"] == SCOPE
        assert [p["user_id"] for p in body["participants"]] == [str(user.pk)]

    def test_non_manager_is_refused(self, other_user):
        r = _client(other_user).post(
            URL, {"kind": "group", "membership": "scope"}, format="json"
        )
        assert r.status_code == 403
        assert r.json()["localizable_error"] == "error.403.chat_rooms_forbidden"

    def test_room_takes_no_participant_list(self, user, other_user):
        r = _client(user).post(
            URL,
            {"kind": "group", "membership": "scope",
             "participant_ids": [str(other_user.pk)]},
            format="json",
        )
        assert r.status_code == 400
        assert r.json()["localizable_error"] == "error.400.chat_invalid_membership"

    @pytest.mark.parametrize("payload", [
        {"kind": "direct", "membership": "scope"},
        {"kind": "group", "membership": "everyone"},
    ])
    def test_scope_membership_only_for_groups(self, user, payload):
        r = _client(user).post(URL, payload, format="json")
        assert r.status_code == 400
        assert r.json()["localizable_error"] == "error.400.chat_invalid_membership"

    def test_explicit_group_keeps_its_shape(self, user, other_user):
        r = _client(user).post(
            URL, {"kind": "group", "participant_ids": [str(other_user.pk)]},
            format="json",
        )
        assert r.status_code == 201
        assert r.json()["membership"] == "explicit"


@pytest.mark.django_db
class TestScopeMembership:
    def test_member_sees_room_before_opening_it(self, user, other_user):
        room = services.create_room(scope_key=SCOPE, title="Общий", creator=user)
        r = _client(other_user).get(URL)
        assert r.status_code == 200
        assert [c["id"] for c in r.json()["items"]] == [str(room.pk)]
        assert ConversationParticipant.objects.filter(
            conversation=room, user=other_user
        ).exists()

    def test_member_reads_and_writes(self, user, other_user):
        room = services.create_room(scope_key=SCOPE, creator=user)
        client = _client(other_user)
        sent = client.post(
            f"{URL}/{room.pk}/messages", {"body": "привет"}, format="json"
        )
        assert sent.status_code == 201
        history = client.get(f"{URL}/{room.pk}/messages")
        assert history.status_code == 200
        assert [m["body"] for m in history.json()["items"]] == ["привет"]

    def test_outsider_is_refused_and_does_not_see_it(self, user, third_user):
        room = services.create_room(scope_key=SCOPE, creator=user)
        client = _client(third_user)
        assert client.get(f"{URL}/{room.pk}/messages").status_code == 403
        r = client.post(f"{URL}/{room.pk}/messages", {"body": "x"}, format="json")
        assert r.status_code == 403
        assert client.get(URL).json()["items"] == []
        assert not ConversationParticipant.objects.filter(
            conversation=room, user=third_user
        ).exists()

    def test_removed_member_loses_the_room_at_once(self, user, other_user):
        room = services.create_room(scope_key=SCOPE, creator=user)
        client = _client(other_user)
        assert client.get(f"{URL}/{room.pk}").status_code == 200
        RoomScope.members.discard(str(other_user.pk))

        assert client.get(f"{URL}/{room.pk}").status_code == 403
        assert client.get(URL).json()["items"] == []
        # The row stays: markers and history are not destroyed by leaving.
        assert ConversationParticipant.objects.filter(
            conversation=room, user=other_user
        ).exists()

    def test_socket_admits_members_only(self, user, other_user, third_user):
        room = services.create_room(scope_key=SCOPE, creator=user)
        assert _is_participant(str(room.pk), str(other_user.pk))
        assert not _is_participant(str(room.pk), str(third_user.pk))


@pytest.mark.django_db
class TestSubjectRoom:
    def test_one_room_per_subject(self, user):
        first, created = services.open_subject_room(
            scope_key=SCOPE, subject_type="post", subject_key="p-1",
            title="Ремонт дороги", creator=user,
        )
        again, created_again = services.open_subject_room(
            scope_key=SCOPE, subject_type="post", subject_key="p-1"
        )
        other, _ = services.open_subject_room(
            scope_key=SCOPE, subject_type="post", subject_key="p-2"
        )
        assert created and not created_again
        assert first.pk == again.pk != other.pk
        assert first.membership == Membership.SCOPE
        assert first.title == "Ремонт дороги"

    def test_same_subject_in_another_scope_is_another_room(self):
        a, _ = services.open_subject_room(
            scope_key=SCOPE, subject_type="post", subject_key="p-1"
        )
        b, _ = services.open_subject_room(
            scope_key="ws-2", subject_type="post", subject_key="p-1"
        )
        assert a.pk != b.pk

    def test_unregistered_subject_type_is_refused(self):
        with pytest.raises(services.UnknownSubjectType):
            services.open_subject_room(
                scope_key=SCOPE, subject_type="listing", subject_key="1"
            )

    def test_comm_function(self, user):
        from stapel_chat.functions import open_subject_room

        out = open_subject_room({
            "scope_key": SCOPE, "subject_type": "post", "subject_key": "p-9",
            "creator_id": str(user.pk),
        })
        assert out["created"] is True
        again = open_subject_room(
            {"scope_key": SCOPE, "subject_type": "post", "subject_key": "p-9"}
        )
        assert again == {"conversation_id": out["conversation_id"], "created": False}
        room = Conversation.objects.get(pk=out["conversation_id"])
        assert list(room.participants.values_list("user_id", flat=True)) == [user.pk]


@pytest.mark.django_db
def test_provider_written_before_rooms_admits_nobody(user):
    class OldProvider(ScopeProvider):
        pass

    provider = OldProvider()
    assert provider.is_scope_member(user, SCOPE) is False
    assert provider.can_manage_rooms(None, SCOPE) is False
