"""One step that gives conversations made without a scope their scope."""
import pytest
from django.core.management import CommandError, call_command

from stapel_chat import services
from stapel_chat.checks import check_scope_membership
from stapel_chat.models import (
    Conversation,
    ConversationKind,
    ConversationParticipant,
    Membership,
    Message,
)
from stapel_chat.scope import DefaultScopeProvider, ScopeProvider
from stapel_chat.subjects import register_subject_type, reset_subject_types

pytestmark = pytest.mark.django_db

SCOPE = "ws-a"


@pytest.fixture(autouse=True)
def listing_type():
    reset_subject_types()
    register_subject_type("listing", {"card_function": "x.cards"})
    yield
    reset_subject_types()


def _run(capsys, *flags):
    call_command("chat_set_scope_key", *flags)
    return capsys.readouterr().out


def _scopes():
    return dict(Conversation.objects.values_list("pk", "scope_key"))


@pytest.fixture
def old(user, other_user):
    """One conversation of every sort, made without a scope."""
    direct = services.create_direct(owner=user, other_user_id=other_user.pk)
    about = services.create_direct(
        owner=user, other_user_id=other_user.pk,
        subject_type="listing", subject_key="7",
    )
    group = services.create_group(owner=user, participant_ids=[other_user.pk])
    support = Conversation.objects.create(kind=ConversationKind.SUPPORT)
    room, _created = services.open_subject_room(
        scope_key="", subject_type="listing", subject_key="7", title="Seven"
    )
    return {"direct": direct, "about": about, "group": group,
            "support": support, "room": room}


def test_every_conversation_without_a_scope_gets_one(old, user, other_user, capsys):
    elsewhere = services.create_direct(
        owner=user, other_user_id=other_user.pk, scope_key="ws-b"
    )
    before = _scopes()
    updated = dict(Conversation.objects.values_list("pk", "updated_at"))
    out = _run(capsys, "--to", SCOPE, "--all")
    assert "conversations to give the scope 'ws-a': 5 of 5 (dry run, add --apply)" in out
    assert "direct 2, group 1, support 1, room 1" in out
    assert _scopes() == before
    out = _run(capsys, "--to", SCOPE, "--all", "--apply")
    assert "conversations given the scope 'ws-a': 5 of 5" in out
    assert _scopes() == {**dict.fromkeys(before, SCOPE), elsewhere.pk: "ws-b"}
    # Nobody's list is reordered.
    assert dict(Conversation.objects.values_list("pk", "updated_at")) == updated
    assert "given the scope 'ws-a': 0 of 0" in _run(capsys, "--to", SCOPE, "--all", "--apply")


def test_the_same_people_find_the_same_thread_afterwards(old, user, other_user, capsys):
    _run(capsys, "--to", SCOPE, "--all", "--apply")
    pair = {"owner": other_user, "other_user_id": user.pk, "scope_key": SCOPE}
    about = {"subject_type": "listing", "subject_key": "7"}
    assert services.create_direct(**pair).pk == old["direct"].pk
    assert services.create_direct(**pair, **about).pk == old["about"].pk
    assert services.open_subject_room(scope_key=SCOPE, **about)[0].pk == old["room"].pk


def test_a_pair_with_a_thread_in_both_is_listed_and_left_alone(
    old, user, other_user, capsys
):
    about = {"subject_type": "listing", "subject_key": "7"}
    there = services.create_direct(
        owner=user, other_user_id=other_user.pk, scope_key=SCOPE
    )
    room, _created = services.open_subject_room(scope_key=SCOPE, **about)
    services.post_message(conversation=old["direct"], sender=user, body="old")
    services.post_message(conversation=there, sender=user, body="new")
    for flags, count in ((), "3 of 5"), (("--apply",), "3 of 5"), (("--apply",), "0 of 2"):
        out = _run(capsys, "--to", SCOPE, "--all", *flags)
        assert f"'ws-a': {count}" in out
        assert "skipped, the scope has a conversation of the same people or subject: 2" in out
        assert f"{old['direct'].pk} {there.pk}" in out
        assert f"{old['room'].pk} {room.pk}" in out
    old["direct"].refresh_from_db()
    assert old["direct"].scope_key == ""
    assert old["direct"].participants.count() == there.participants.count() == 2
    assert set(Message.objects.values_list("conversation_id", "body")) >= {
        (old["direct"].pk, "old"), (there.pk, "new"),
    }


def test_a_collision_that_appears_meanwhile_stops_nothing(old, monkeypatch, capsys):
    """Somebody opens the thread between the look and the write."""
    from stapel_chat.management.commands import chat_set_scope_key as command

    services.create_direct(
        owner=old["group"].owner,
        other_user_id=old["direct"].participants.exclude(
            user_id=old["group"].owner_id).get().user_id,
        scope_key=SCOPE,
    )
    look, asked = command._holder, []

    def blind(conv, key):
        asked.append(conv.pk)
        return None if asked.count(conv.pk) == 1 else look(conv, key)

    monkeypatch.setattr(command, "_holder", blind)
    out = _run(capsys, "--to", SCOPE, "--all", "--apply")
    assert "'ws-a': 4 of 5" in out
    assert "same people or subject: 1" in out
    assert _scopes()[old["direct"].pk] == ""


def test_named_conversations_only_and_back_again(old, capsys):
    before = _scopes()
    ids = [str(old["direct"].pk), str(old["group"].pk)]
    assert "'ws-a': 2 of 2" in _run(
        capsys, "--to", SCOPE, "--conversation", *ids, "--apply")
    assert _scopes() == {**before, old["direct"].pk: SCOPE, old["group"].pk: SCOPE}
    # One of them has moved on: it is listed, never pulled back.
    Conversation.objects.filter(pk=old["group"].pk).update(scope_key="ws-b")
    out = _run(capsys, "--to", SCOPE, "--conversation", *ids, "--apply")
    assert "'ws-a': 0 of 2" in out
    assert "in the scope already: 1" in out
    assert "skipped, in a scope other than '': 1" in out
    assert f"{old['group'].pk} ws-b" in out
    assert "'': 1 of 1" in _run(capsys, "--from", SCOPE, "--to", "", "--all", "--apply")
    old["direct"].refresh_from_db()
    assert (old["direct"].scope_key, old["direct"].direct_key[0]) == ("", "\x1f")


def test_a_key_left_behind_by_a_hand_edit_is_repaired_with_the_scope(
    old, user, other_user, capsys
):
    """Only ``scope_key`` was changed in the admin; the pair's key was not."""
    Conversation.objects.filter(pk=old["direct"].pk).update(scope_key="typo")
    _run(capsys, "--from", "typo", "--to", SCOPE, "--all", "--apply")
    again = services.create_direct(
        owner=user, other_user_id=other_user.pk, scope_key=SCOPE
    )
    assert again.pk == old["direct"].pk


def test_an_erased_person_does_not_change_whose_thread_it_is(old, other_user, capsys):
    was = old["direct"].direct_key
    ConversationParticipant.objects.filter(user=other_user).delete()
    _run(capsys, "--to", SCOPE, "--all", "--apply")
    old["direct"].refresh_from_db()
    assert old["direct"].direct_key == SCOPE + was


@pytest.mark.parametrize("flags, why", [
    (["--all"], "required: --to"),
    (["--to", SCOPE], "say which"),
    (["--to", SCOPE, "--all", "--conversation", "x"], "say which"),
    (["--to", "", "--all"], "the same scope"),
    (["--to", " ws-a", "--all"], "not a scope key"),
    (["--to", "x" * 256, "--all"], "not a scope key"),
    (["--to", "a\x1fb", "--all"], "not a scope key"),
    (["--to", SCOPE, "--conversation", "not-an-id"], "takes conversation ids"),
    (["--to", SCOPE, "--conversation", "6f1c1f2e-0000-4000-8000-000000000000"],
     "no such conversation"),
])
def test_an_unclear_order_is_refused_before_anything_is_written(old, flags, why):
    before = _scopes()
    with pytest.raises(CommandError, match=why):
        call_command("chat_set_scope_key", *flags, "--apply")
    assert _scopes() == before


# ── the audit and the check ──────────────────────────────────────────────


class Scoped(DefaultScopeProvider):
    def filter(self, queryset, request):
        return queryset.filter(scope_key=SCOPE)


class WithoutMembers(ScopeProvider):
    def filter(self, queryset, request):
        return queryset.filter(scope_key=SCOPE)


class WithMembers(WithoutMembers):
    def is_scope_member(self, user, scope_key):
        return True


def test_the_audit_counts_conversations_without_a_scope(old, settings, capsys):
    settings.STAPEL_CHAT = {"WORKSPACE_BOUNDARY": "off"}
    Conversation.objects.filter(pk=old["group"].pk).update(scope_key=SCOPE)
    call_command("chat_audit_workspace_boundary", "--verbose")
    out = capsys.readouterr().out
    # The shipped provider has one global scope: a count, and no list.
    assert "conversations with an empty scope_key: 4 of 5" in out
    assert f"{old['direct'].pk} direct" not in out
    settings.STAPEL_CHAT = {
        "WORKSPACE_BOUNDARY": "off", "SCOPE_PROVIDER": f"{__name__}.Scoped",
    }
    call_command("chat_audit_workspace_boundary", "--verbose")
    out = capsys.readouterr().out
    assert "conversations with an empty scope_key: 4 of 5" in out
    assert f"{old['direct'].pk} direct" in out
    assert f"{old['room'].pk} room" in out
    assert Conversation.objects.filter(membership=Membership.SCOPE, scope_key="").exists()


@pytest.mark.parametrize("name, ids", [
    ("WithoutMembers", ["stapel_chat.W019"]), ("WithMembers", []), ("Scoped", []),
])
def test_a_provider_that_filters_and_knows_no_members_warns(settings, name, ids):
    settings.STAPEL_CHAT = {"SCOPE_PROVIDER": f"{__name__}.{name}"}
    assert [m.id for m in check_scope_membership(None)] == ids


def test_the_shipped_and_a_broken_provider_do_not(settings):
    assert check_scope_membership(None) == []
    settings.STAPEL_CHAT = {"SCOPE_PROVIDER": "stapel_chat.does.not.Exist"}
    assert check_scope_membership(None) == []
