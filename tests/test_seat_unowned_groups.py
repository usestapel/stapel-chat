"""One step that gives the groups made before an owner was stored their owner."""
import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from stapel_chat import services
from stapel_chat.models import Conversation, ConversationKind, ConversationParticipant

from .space import people, refused, silence_workspaces, suspend  # noqa: F401
from .test_group_ownership import _delete_row_unaware, _group, _legacy, _say, _write

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workspaces")]

OFF = {"WORKSPACE_BOUNDARY": "off"}


def _seat(capsys, *flags):
    call_command("chat_transfer_group_ownership", "--all-unowned", "--earliest", *flags)
    return capsys.readouterr().out


def _owner(conv):
    conv.refresh_from_db()
    return conv.owner_id, conv.owner_derived


def test_every_group_is_seated_before_the_rule_goes_on(
    people, api_client, settings, capsys  # noqa: F811
):
    settings.STAPEL_CHAT = OFF
    old = [_legacy(people, "mate"), _legacy(people, "gone", "mate")]
    new = _group(people, "mate")
    out = _seat(capsys)
    assert "groups to give an owner: 2 of 3 (dry run, add --apply)" in out
    assert [_owner(c) for c in old] == [(None, None)] * 2
    out = _seat(capsys, "--apply")
    assert "groups given an owner: 2 of 3" in out
    assert [_owner(c) for c in old] == [(people["me"].pk, False)] * 2
    assert _owner(new) == (people["me"].pk, None)
    assert "groups given an owner: 0 of 3" in _seat(capsys, "--apply")  # again
    settings.STAPEL_CHAT = {"WORKSPACE_BOUNDARY": "required"}
    assert _write(api_client, people["mate"], old[0]).status_code == 201


def test_a_group_nobody_seated_is_read_only_and_keeps_its_history(
    people, api_client, settings, capsys  # noqa: F811
):
    settings.STAPEL_CHAT = OFF
    conv = _legacy(people, "mate")
    _say(conv, people["mate"], "kept")
    suspend(people["me"])
    out = _seat(capsys, "--apply")
    assert "groups given an owner: 0 of 1" in out
    assert "earliest participant is in no workspace: 1" in out
    assert f"{conv.pk} {people['me'].pk}" in out
    assert _owner(conv) == (None, None)
    settings.STAPEL_CHAT = {}
    refused(_write(api_client, people["mate"], conv))
    answer = api_client.get(f"/chat/api/v1/conversations/{conv.pk}/messages")
    assert [m["body"] for m in answer.json()["items"]] == ["kept"]


def test_a_group_with_something_known_about_it_is_not_guessed(people, capsys):  # noqa: F811
    """Its owner is gone: who inherits is asked about, or an operator's choice."""
    remembers = _group(people, "gone", "mate")
    _say(remembers, people["me"])
    Conversation.objects.filter(pk=remembers.pk).update(owner=None)
    marked = _legacy(people, "mate")
    ConversationParticipant.objects.filter(
        conversation=marked, user=people["mate"]
    ).update(cut_seq=0, cut_provisional=False)
    out = _seat(capsys, "--apply")
    assert "groups given an owner: 0 of 2" in out
    assert "had an owner, name the next one yourself: 2" in out
    assert (_owner(remembers)[0], _owner(marked)[0]) == (None, None)


def test_nor_one_whose_stored_owner_is_gone(people, settings, capsys):  # noqa: F811
    settings.STAPEL_CHAT = OFF
    conv = _group(people, "gone", "mate")
    ConversationParticipant.objects.update(via_workspace=None)
    was = conv.owner_id
    _delete_row_unaware(people)
    assert "name the next one yourself: 1" in _seat(capsys, "--apply")
    assert _owner(conv)[0] == was


def test_nor_one_with_no_first_participant(people, capsys):  # noqa: F811
    tied = _legacy(people, "mate")
    ConversationParticipant.objects.update(created_at=timezone.now())
    empty = Conversation.objects.create(kind=ConversationKind.GROUP)
    out = _seat(capsys, "--apply")
    assert "no single earliest participant: 2" in out
    assert str(tied.pk) in out and str(empty.pk) in out
    assert (_owner(tied)[0], _owner(empty)[0]) == (None, None)


def test_a_system_line_before_the_step_does_not_stand_in_its_way(
    people, api_client, capsys  # noqa: F811
):
    """The rule went on first: everybody carries a provisional mark."""
    conv = _legacy(people, "mate")
    services.post_system_message(conv.pk, "chat.call.ended")
    assert "groups given an owner: 1 of 1" in _seat(capsys, "--apply")
    for name in ("me", "mate"):
        assert _write(api_client, people[name], conv).status_code == 201


def test_a_transfer_in_between_is_not_overwritten(people, monkeypatch, capsys):  # noqa: F811
    from stapel_chat import boundary

    conv, real = _legacy(people, "mate"), boundary.active

    def active(*args):
        services.transfer_group_ownership(conversation=conv, new_owner_id=people["mate"].pk)
        return real(*args)

    monkeypatch.setattr(boundary, "active", active)
    assert "groups given an owner: 0 of 1" in _seat(capsys, "--apply")
    assert _owner(conv) == (people["mate"].pk, False)


def test_without_an_answer_nothing_is_written(people, capsys):  # noqa: F811
    conv = _legacy(people, "mate")
    silence_workspaces()
    with pytest.raises(CommandError, match="run it again"):
        _seat(capsys, "--apply")
    assert _owner(conv) == (None, None)


@pytest.mark.parametrize("flags", [
    ("--all-unowned",), ("--earliest",), ("--owner=1",),
    ("--all-unowned", "--earliest", "--conversation=1"),
    ("--all-unowned", "--earliest", "--owner=1"),
    ("--all-unowned", "--earliest", "--readmit"),
])
def test_the_flags_go_together_or_not_at_all(flags):
    with pytest.raises(CommandError):
        call_command("chat_transfer_group_ownership", *flags, "--apply")
