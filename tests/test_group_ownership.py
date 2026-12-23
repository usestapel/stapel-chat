"""Whom a group is anchored on, and who may never become that person.

The owner decides who a group reaches, so the wrong heir is a leak: somebody cut
off who became the owner would read everything withheld from them, and lock the
others out.
"""
import pytest
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import connection

from stapel_chat import boundary, cutoff, services
from stapel_chat.gdpr import ChatGDPRProvider
from stapel_chat.models import (
    Conversation,
    ConversationKind,
    ConversationParticipant,
    Message,
)

from .space import (  # noqa: F401 — `people` is a fixture
    URL,
    as_user,
    people,
    refused,
    silence_workspaces,
    suspend,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workspaces")]

SECRET = "zebra"


def _erase_data(people):  # noqa: F811
    ChatGDPRProvider().delete(people["me"].pk)


def _leave_workspaces(people):  # noqa: F811
    """Not left to the cascade: the test project installs the app per test, and
    the user model may have listed its relations before."""
    from stapel_workspaces.models import Workspace, WorkspaceMember

    Workspace.objects.filter(owner=people["me"]).update(owner=people["mate"])
    WorkspaceMember.objects.filter(user=people["me"]).delete()


def _delete_row(people):  # noqa: F811
    _leave_workspaces(people)
    people["me"].delete()


def _delete_row_unaware(people):  # noqa: F811
    """What a process that does not know the column does: the owner id stays."""
    me = people["me"]
    _leave_workspaces(people)
    ConversationParticipant.objects.filter(user=me).delete()
    Message.objects.filter(sender=me).update(sender=None)
    rows = type(me).objects.filter(pk=me.pk)
    rows._raw_delete(rows.db)
    connection.check_constraints()


GONE = [_erase_data, _delete_row, _delete_row_unaware]


def _group(people, *names):  # noqa: F811
    return services.create_group(
        owner=people["me"], participant_ids=[people[n].pk for n in names]
    )


def _say(conv, who, body="x"):
    conv.refresh_from_db()
    return services.post_message(conversation=conv, sender=who, body=body)


def _bodies(client, user, conv):
    answer = as_user(client, user).get(f"{URL}/{conv.pk}/messages")
    assert answer.status_code == 200, answer.content
    return [m["body"] for m in answer.json()["items"] if m["body"]]


def _write(client, user, conv):
    return as_user(client, user).post(
        f"{URL}/{conv.pk}/messages", {"body": "x"}, format="json"
    )


def _row(user, conv):
    return ConversationParticipant.objects.get(conversation=conv, user=user)


# ── the owner is gone ────────────────────────────────────────────────────


@pytest.mark.parametrize("remembered", [True, False])
@pytest.mark.parametrize("remove", GONE)
def test_a_cut_off_person_does_not_inherit_the_group(
    people, api_client, remove, remembered  # noqa: F811
):
    """They are the earliest participant left, and still nobody's owner."""
    mate, gone = people["mate"], people["gone"]
    conv = _group(people, "gone", "mate")
    _say(conv, mate, "kept")
    suspend(gone)
    _say(conv, mate, SECRET)
    assert _bodies(api_client, gone, conv) == ["kept"]
    if not remembered:
        ConversationParticipant.objects.update(via_workspace=None)
    remove(people)
    cache.clear()  # the last "still outside"
    assert _bodies(api_client, gone, conv) == ["kept"]
    if remembered or remove is _erase_data:  # erasure asks beside the owner
        assert _write(api_client, mate, conv).status_code == 201
        heir = (mate.pk, True)
    else:
        refused(_write(api_client, mate, conv))
        heir = (None, None)
    refused(_write(api_client, gone, conv))
    conv.refresh_from_db()
    if remove is not _delete_row_unaware or heir[0]:
        assert (conv.owner_id, conv.owner_derived) == heir
    assert _bodies(api_client, gone, conv) == ["kept"]


@pytest.mark.parametrize("remove", GONE)
def test_nor_does_one_who_fell_outside_and_is_not_cut_yet(people, api_client, remove):  # noqa: F811
    mate, gone = people["mate"], people["gone"]
    conv = _group(people, "gone", "mate")
    _say(conv, mate, "kept")
    suspend(gone)  # nothing was written since, so no mark
    remove(people)
    assert _write(api_client, mate, conv).status_code == 201
    conv.refresh_from_db()
    assert conv.owner_id == mate.pk
    _say(conv, mate, SECRET)
    assert SECRET not in _bodies(api_client, gone, conv)


def test_the_heir_is_not_chosen_while_nobody_answers(people, api_client):  # noqa: F811
    mate, gone = people["mate"], people["gone"]
    conv = _group(people, "gone", "mate")
    _say(conv, mate, "kept")
    suspend(gone)
    working = dict(_providers())
    silence_workspaces()
    ChatGDPRProvider().delete(people["me"].pk)  # erasure needs no answer
    conv.refresh_from_db()
    assert conv.owner_id is None
    assert _write(api_client, mate, conv).status_code == 503
    services.post_system_message(conv.pk, "chat.call.ended")
    # Whoever reads the line has to be confirmed first.
    assert _marks(conv) == {"mate": (1, True), "gone": (1, True)}
    _providers().update(working)
    cache.clear()  # the last "nobody could say", good for LIFT_ANSWER_S seconds
    assert _write(api_client, mate, conv).status_code == 201
    conv.refresh_from_db()
    assert conv.owner_id == mate.pk


def _providers():
    from stapel_core.comm import function_registry

    return function_registry._providers


def test_with_everybody_cut_off_nobody_inherits(people, api_client, capsys):  # noqa: F811
    me, mate, gone = people["me"], people["mate"], people["gone"]
    conv = _group(people, "gone", "mate")
    _say(conv, me, "kept")
    suspend(gone)
    suspend(mate)
    services.post_system_message(conv.pk, SECRET)
    _erase_data(people)
    cache.clear()
    suspend(mate, on=False)
    for user in (gone, mate):
        assert SECRET not in _bodies(api_client, user, conv)
        refused(_write(api_client, user, conv))
    call_command("chat_audit_workspace_boundary", "--verbose")
    assert "without a derivable owner: 1 of 1" in capsys.readouterr().out


def test_a_mark_is_not_lifted_by_comparing_somebody_with_themselves(people):  # noqa: F811
    gone = people["gone"]
    conv = _group(people, "gone", "mate")
    suspend(gone)
    _say(conv, people["mate"], SECRET)
    # Whatever wrote it: the cut-off person stored as the owner, inside again.
    Conversation.objects.filter(pk=conv.pk).update(owner=gone)
    ConversationParticipant.objects.exclude(user=gone).delete()
    suspend(gone, on=False)
    cutoff.lift(gone.pk)
    assert _row(gone, conv).cut_seq == 0


def test_a_mark_stays_while_nobody_answers(people):  # noqa: F811
    gone = people["gone"]
    conv = _group(people, "gone", "mate")
    suspend(gone)
    _say(conv, people["mate"], SECRET)
    suspend(gone, on=False)
    silence_workspaces()
    for _again in range(2):  # the second one from memory
        with pytest.raises(boundary.WorkspaceCheckUnavailable):
            cutoff.lift(gone.pk, conv.pk)
    assert _row(gone, conv).cut_seq == 0


def test_an_older_yes_does_not_lift_a_newer_mark(people, monkeypatch):  # noqa: F811
    """Between the answer and the lift they fell outside again, and somebody
    wrote."""
    me, gone = people["me"], people["gone"]
    conv = _group(people, "gone", "mate")
    suspend(gone)
    _say(conv, me, "withheld")
    suspend(gone, on=False)
    real, meanwhile = boundary.shared, []

    def answer(door, anchor, *args):
        found = real(door, anchor, *args)
        if str(anchor) == str(gone.pk) and not meanwhile:
            meanwhile.append(1)
            suspend(gone)
            _say(conv, me, SECRET)
        return found

    monkeypatch.setattr(boundary, "shared", answer)
    with pytest.raises(boundary.WorkspaceCheckUnavailable):
        cutoff.lift(gone.pk, conv.pk)
    assert meanwhile and _row(gone, conv).cut_seq == 0


def test_a_merged_owner_is_not_left_cut_off(people):  # noqa: F811
    """The surviving account was cut off; the merged one owned the group."""
    from stapel_chat.actions import _merge_participations

    me, gone = people["me"], people["gone"]
    conv = _group(people, "gone", "mate")
    suspend(gone)
    _say(conv, me, "x")
    Conversation.objects.update(owner=gone)
    _merge_participations(me.pk, gone.pk)
    assert _row(gone, conv).cut_seq is None
    assert cutoff.anchor(conv.pk) == gone.pk


# ── nobody could say ─────────────────────────────────────────────────────


@pytest.fixture
def outage(people):  # noqa: F811
    """A system line during an outage; "gone" fell outside before it. Calling
    the result brings the service back, LIFT_ANSWER_S later."""
    conv = _group(people, "gone", "mate")
    _say(conv, people["mate"], "kept")
    suspend(people["gone"])
    working = dict(_providers())
    silence_workspaces()
    services.post_system_message(conv.pk, SECRET)

    def back():
        _providers().update(working)
        cache.clear()

    back.conv = conv
    return back


def _marks(conv):
    return {
        p.user.username: (p.cut_seq, p.cut_provisional)
        for p in conv.participants.select_related("user")
    }


def test_marks_without_an_answer_are_provisional_until_there_is_one(
    people, api_client, outage  # noqa: F811
):
    conv, mate, gone = outage.conv, people["mate"], people["gone"]
    assert _marks(conv) == {"me": (1, True), "mate": (1, True), "gone": (1, True)}
    for user in (mate, gone):
        assert _bodies(api_client, user, conv) == ["kept"]
    outage()
    assert sorted(_bodies(api_client, mate, conv)) == ["kept", SECRET]
    assert _bodies(api_client, gone, conv) == ["kept"]
    assert _marks(conv) == {"me": (1, True), "mate": (None, None), "gone": (1, False)}
    assert SECRET in _bodies(api_client, people["me"], conv)
    assert _marks(conv)["me"] == (None, None)


def test_a_no_beside_a_suspended_owner_confirms_nothing(people, api_client, outage):  # noqa: F811
    outage()
    suspend(people["me"])
    assert _bodies(api_client, people["mate"], outage.conv) == ["kept"]
    assert _marks(outage.conv)["mate"] == (1, True)


@pytest.mark.parametrize("remove", GONE)
def test_an_owner_erased_during_an_outage_has_a_provisional_heir(
    people, api_client, outage, remove  # noqa: F811
):
    conv, mate, gone = outage.conv, people["mate"], people["gone"]
    remove(people)
    # While nobody answers: no decision, and the old history.
    assert _write(api_client, mate, conv).status_code == 503
    assert _bodies(api_client, mate, conv) == ["kept"]
    conv.refresh_from_db()
    assert conv.owner_id is None or remove is _delete_row_unaware
    assert _marks(conv) == {"mate": (1, True), "gone": (1, True)}
    outage()
    # The outsider comes first and is older.
    assert _bodies(api_client, gone, conv) == ["kept"]
    refused(_write(api_client, gone, conv))
    assert _write(api_client, mate, conv).status_code == 201
    conv.refresh_from_db()
    assert (conv.owner_id, conv.owner_derived) == (mate.pk, True)
    assert _marks(conv) == {"mate": (None, None), "gone": (1, False)}
    assert SECRET in _bodies(api_client, mate, conv)


def test_nobody_provisional_qualifies(people, api_client, outage, capsys):  # noqa: F811
    _erase_data(people)
    outage()
    suspend(people["mate"])
    refused(_write(api_client, people["mate"], outage.conv))
    call_command("chat_audit_workspace_boundary")
    assert "without a derivable owner: 1 of 1" in capsys.readouterr().out


def test_an_owner_erased_after_the_outage_passes_it_to_the_provisional(
    people, api_client, outage  # noqa: F811
):
    outage()
    _erase_data(people)
    outage.conv.refresh_from_db()
    assert outage.conv.owner_id == people["mate"].pk
    assert _marks(outage.conv)["mate"] == (None, None)


def test_a_group_is_handed_to_the_provisional_and_not_to_the_confirmed(
    people, api_client, outage, caplog  # noqa: F811
):
    conv, mate, gone = outage.conv, people["mate"], people["gone"]
    outage()
    assert _bodies(api_client, gone, conv) == ["kept"]  # confirmed
    with pytest.raises(CommandError):
        _transfer(conv, gone, "--apply")
    _transfer(conv, mate)
    assert _marks(conv)["mate"] == (1, True)  # a dry run
    with caplog.at_level("INFO"):
        _transfer(conv, mate, "--apply")
    assert "provisional cut-off is lifted" in caplog.text
    # The cut confirmed under the owner who was is the operator's from now on.
    assert _marks(conv) == {"me": (1, True), "mate": (None, None), "gone": (1, None)}
    assert _write(api_client, mate, conv).status_code == 201


# ── the owner is in no workspace ─────────────────────────────────────────


@pytest.fixture
def adrift(people):  # noqa: F811
    """The owner is suspended, and a system line comes in meanwhile."""
    conv = _group(people, "gone", "mate")
    _say(conv, people["mate"], "kept")
    suspend(people["me"])
    services.post_system_message(conv.pk, SECRET)
    return conv


def test_a_suspended_owner_confirms_nobody_s_cut(people, api_client, adrift):  # noqa: F811
    for name in ("me", "mate", "gone"):
        refused(_write(api_client, people[name], adrift))
        assert _bodies(api_client, people[name], adrift) == ["kept"]
    assert _marks(adrift) == {n: (1, True) for n in ("me", "mate", "gone")}


def test_an_owner_back_inside_finds_the_group_as_it_was(people, api_client, adrift):  # noqa: F811
    suspend(people["me"], on=False)
    for name in ("me", "mate", "gone"):
        assert _write(api_client, people[name], adrift).status_code == 201
        assert SECRET in _bodies(api_client, people[name], adrift)
    # The rule itself is back too.
    suspend(people["gone"])
    _say(adrift, people["mate"])
    assert _row(people["gone"], adrift).cut_seq is not None


@pytest.mark.parametrize("remove", GONE)
def test_an_owner_erased_while_suspended_has_an_heir(people, api_client, adrift, remove):  # noqa: F811
    remove(people)
    for name in ("mate", "gone"):
        assert _write(api_client, people[name], adrift).status_code == 201
    adrift.refresh_from_db()
    assert adrift.owner_id == people["gone"].pk  # the earliest


def test_a_suspended_owner_s_group_is_counted_and_handed_over(
    people, api_client, adrift, capsys  # noqa: F811
):
    call_command("chat_audit_workspace_boundary", "--verbose")
    out = capsys.readouterr().out
    assert "owner is in no workspace, read-only until transferred: 1 of 1" in out
    assert "outside the owner's workspaces: 0 of 1" in out
    _transfer(adrift, people["mate"], "--apply")
    for name in ("mate", "gone"):
        assert _write(api_client, people[name], adrift).status_code == 201
    refused(_write(api_client, people["me"], adrift))


def test_a_suspended_owner_alone_does_not_write_either(people, api_client):  # noqa: F811
    conv = _group(people)
    assert _write(api_client, people["me"], conv).status_code == 201
    suspend(people["me"])
    refused(_write(api_client, people["me"], conv))


def test_a_group_nobody_answers_for_is_named_in_the_log_once(people, api_client, caplog):  # noqa: F811
    conv = _group(people, "mate")
    silence_workspaces()
    for _again in range(3):
        assert _write(api_client, people["mate"], conv).status_code == 503
    named = [r for r in caplog.records if f"group {conv.pk}" in r.getMessage()]
    assert [r.levelname for r in named] == ["WARNING"]


# ── hiding is not leaving ────────────────────────────────────────────────


def _legacy(people, *names):  # noqa: F811
    """A group from before the owner was stored, its rows in this order."""
    conv = Conversation.objects.create(kind=ConversationKind.GROUP)
    ConversationParticipant.objects.bulk_create(
        [ConversationParticipant(conversation=conv, user=people["me"])]
    )
    for name in names:
        ConversationParticipant.objects.bulk_create(
            [ConversationParticipant(conversation=conv, user=people[name])]
        )
    return conv


def test_who_hid_the_thread_stays_its_owner(people, api_client):  # noqa: F811
    me, mate = people["me"], people["mate"]
    conv = _legacy(people, "foreign", "mate")
    Conversation.objects.update(owner=me)
    assert as_user(api_client, me).delete(f"{URL}/{conv.pk}").status_code == 204
    conv.refresh_from_db()
    assert conv.owner_id == me.pk
    assert _write(api_client, mate, conv).status_code == 201
    refused(_write(api_client, people["foreign"], conv))
    assert _write(api_client, me, conv).status_code == 201


# ── the operator's control ───────────────────────────────────────────────


def _transfer(conv, user, *flags):
    call_command(
        "chat_transfer_group_ownership",
        f"--conversation={conv.pk}", f"--owner={getattr(user, 'pk', user)}", *flags,
    )


def test_an_operator_hands_a_group_over(people, api_client, capsys):  # noqa: F811
    mate, foreign = people["mate"], people["foreign"]
    conv = _legacy(people, "foreign", "mate")
    Conversation.objects.update(owner=foreign, owner_derived=True)
    refused(_write(api_client, mate, conv))
    _transfer(conv, mate)
    assert "dry run" in capsys.readouterr().out
    conv.refresh_from_db()
    assert conv.owner_id == foreign.pk
    for _again in range(2):
        _transfer(conv, mate, "--apply")
    assert "nothing to do" in capsys.readouterr().out
    conv.refresh_from_db()
    assert (conv.owner_id, conv.owner_derived) == (mate.pk, False)
    assert _write(api_client, mate, conv).status_code == 201
    refused(_write(api_client, foreign, conv))


def test_a_group_is_handed_only_to_somebody_it_reaches(people):  # noqa: F811
    gone, me = people["gone"], people["me"]
    conv = _group(people, "gone", "mate")
    suspend(gone)
    _say(conv, me)
    for nobody in (gone, people["foreign"], "not-an-id"):
        with pytest.raises(CommandError):
            _transfer(conv, nobody, "--apply")
    room = services.create_room(scope_key="", creator=me)
    direct = services.create_direct(owner=me, other_user_id=people["mate"].pk)
    for other in (room, direct):
        with pytest.raises(CommandError):
            _transfer(other, me, "--apply")
    with pytest.raises(CommandError):
        _transfer(people["ours"], me, "--apply")
    conv.refresh_from_db()
    assert conv.owner_id == me.pk


def test_a_group_nobody_owns_can_be_given_an_owner(
    people, api_client, monkeypatch  # noqa: F811
):
    from django.utils import timezone

    from stapel_chat import realtime

    sent = []
    monkeypatch.setattr(realtime, "broadcast_message", lambda *a, **k: sent.append(a))
    mate = people["mate"]
    conv = _legacy(people, "mate")
    ConversationParticipant.objects.update(created_at=timezone.now())
    refused(_write(api_client, mate, conv))
    services.post_system_message(conv.pk, "chat.call.ended")
    parties = services.conversation_participants([str(conv.pk)])[str(conv.pk)]
    assert parties["participants"] == [] and sent == []
    _transfer(conv, mate, "--apply")
    assert _write(api_client, mate, conv).status_code == 201


def test_the_audit_names_whom_to_review_before_the_rule_is_on(people, settings, capsys):  # noqa: F811
    settings.STAPEL_CHAT = {"WORKSPACE_BOUNDARY": "off"}
    old = _legacy(people, "foreign", "mate")
    _group(people, "mate")
    call_command("chat_audit_workspace_boundary", "--verbose")
    out = capsys.readouterr().out
    assert "without a derivable owner: 1 of 2" in out
    assert f"{old.pk} earliest participant {people['me'].pk}" in out
    old.refresh_from_db()
    assert old.owner_id is None
    settings.STAPEL_CHAT = {}
    # An owner the library chose.
    Conversation.objects.filter(pk=old.pk).update(owner=people["me"], owner_derived=True)
    call_command("chat_audit_workspace_boundary")
    assert "derived, not stored at creation: 1 of 2" in capsys.readouterr().out
    # Naming the same person confirms them.
    _transfer(old, people["me"], "--apply")
    call_command("chat_audit_workspace_boundary")
    assert "derived, not stored at creation: 0 of 2" in capsys.readouterr().out


# ── the columns ──────────────────────────────────────────────────────────


def test_the_owner_is_indexed_and_not_constrained():
    with connection.cursor() as cursor:
        found = connection.introspection.get_constraints(
            cursor, Conversation._meta.db_table
        )
    on_owner = {n: c for n, c in found.items() if c["columns"] == ["owner_id"]}
    assert set(on_owner) == {"chat_conv_owner"}
    assert on_owner["chat_conv_owner"]["index"]
    assert not on_owner["chat_conv_owner"]["foreign_key"]
