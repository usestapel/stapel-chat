"""The states a participant's mark and a group's owner go through (MODULE.md §9b).

An heir is chosen on a yes and never on "nobody else is left"; what was withheld
under one owner is not shown under the next; a line stored while nobody can tell
who is inside reaches nobody unconfirmed.
"""
import pytest
from channels.db import database_sync_to_async
from django.core.cache import cache
from django.core.management import CommandError, call_command

from stapel_chat import boundary, cutoff, presence, realtime, services
from stapel_chat.models import (
    Conversation,
    ConversationParticipant,
    Message,
)

from .space import (  # noqa: F401 — `people` is a fixture
    join,
    people,
    refused,
    silence_workspaces,
    suspend,
)
from .test_group_ownership import (
    GONE,
    _bodies,
    _erase_data,
    _group,
    _marks,
    _providers,
    _row,
    _say,
    _write,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workspaces")]

SECRET = "zebra"


def _suspend_in(workspace, user, on=True):
    from django.utils import timezone
    from stapel_workspaces.models import WorkspaceMember

    WorkspaceMember.objects.filter(user=user, workspace=workspace).update(
        suspended_at=timezone.now() if on else None
    )


def _owner(conv):
    conv.refresh_from_db()
    return conv.owner.username if conv.owner_id else None


# ── who inherits ─────────────────────────────────────────────────────────


@pytest.fixture
def outsider_first(people):  # noqa: F811
    """"gone" shared a workspace with the owner and is active elsewhere; "mate"
    is an insider an administrator added. "gone" falls out of the owner's."""
    join(people["theirs"], people["gone"])
    conv = _group(people, "gone")
    _say(conv, people["me"], "kept")
    ConversationParticipant.objects.create(conversation=conv, user=people["mate"])
    _suspend_in(people["ours"], people["gone"])
    return conv


@pytest.mark.parametrize("remove", GONE)
def test_the_only_unmarked_participant_is_asked_about_too(
    people, api_client, outsider_first, remove  # noqa: F811
):
    remove(people)
    refused(_write(api_client, people["gone"], outsider_first))
    assert _write(api_client, people["mate"], outsider_first).status_code == 201
    assert _owner(outsider_first) == "mate"


@pytest.mark.parametrize("remove", GONE)
def test_nobody_still_inside_is_nobody_s_heir(people, api_client, remove):  # noqa: F811
    for name in ("mate", "gone"):
        join(people["theirs"], people[name])
    conv = _group(people, "gone", "mate")
    _say(conv, people["mate"], "kept")
    for name in ("mate", "gone"):
        _suspend_in(people["ours"], people[name])
    remove(people)
    for name in ("mate", "gone"):
        refused(_write(api_client, people[name], conv))
        assert _bodies(api_client, people[name], conv) == ["kept"]


def test_with_nothing_remembered_nobody_inherits(people, api_client, capsys):  # noqa: F811
    conv = _group(people, "mate")
    _say(conv, people["me"], "kept")
    ConversationParticipant.objects.update(via_workspace=None)
    Conversation.objects.update(owner=None)
    refused(_write(api_client, people["mate"], conv))
    call_command("chat_audit_workspace_boundary", "--verbose")
    out = capsys.readouterr().out
    assert "without a derivable owner: 1 of 1" in out
    assert f"{conv.pk} earliest participant {people['me'].pk}" in out


@pytest.mark.parametrize("remove", GONE)
def test_inheriting_confirms_nobody_s_mark_in_the_same_step(
    people, api_client, remove  # noqa: F811
):
    conv = _group(people, "gone", "mate")
    _say(conv, people["me"], "kept")
    suspend(people["gone"])
    remove(people)
    assert _write(api_client, people["mate"], conv).status_code == 201
    if remove is not _erase_data:  # erasure had stored the heir before
        assert _marks(conv)["gone"] == (1, True)
    refused(_write(api_client, people["gone"], conv))
    assert _marks(conv)["gone"] == (1, False)


@pytest.mark.parametrize("remove", GONE)
def test_a_confirmed_cut_outlives_its_owner(people, api_client, remove):  # noqa: F811
    """"gone" shares a workspace with the heir, not with the owner who was."""
    join(people["theirs"], people["gone"])
    join(people["theirs"], people["mate"])
    conv = _group(people, "gone", "mate")
    _say(conv, people["mate"], "kept")
    _suspend_in(people["ours"], people["gone"])
    _say(conv, people["me"], SECRET)
    assert _marks(conv)["gone"] == (1, False)
    remove(people)
    for _again in range(2):
        cache.clear()
        assert _bodies(api_client, people["gone"], conv) == ["kept"]
        refused(_write(api_client, people["gone"], conv))
    assert _write(api_client, people["mate"], conv).status_code == 201
    assert _owner(conv) == "mate"
    cache.clear()
    assert _bodies(api_client, people["gone"], conv) == ["kept"]


# ── the operator's way out ───────────────────────────────────────────────


def _command(conv, *flags):
    call_command("chat_transfer_group_ownership", f"--conversation={conv.pk}", *flags)


@pytest.fixture
def cut(people):  # noqa: F811
    """"gone" is cut, confirmed, and inside again under the next owner."""
    conv = _group(people, "gone", "mate")
    suspend(people["gone"])
    _say(conv, people["me"], SECRET)
    _erase_data(people)
    suspend(people["gone"], on=False)
    assert _owner(conv) == "mate"
    return conv


@pytest.mark.django_db(transaction=True)
def test_an_operator_readmits_a_participant(people, api_client, cut, caplog, capsys):  # noqa: F811
    gone = people["gone"]
    assert _bodies(api_client, gone, cut) == []
    with caplog.at_level("INFO"):
        _command(cut, f"--readmit={gone.pk}")
        assert "dry run" in capsys.readouterr().out
        assert _row(gone, cut).cut_seq == 0 and "readmitted" not in caplog.text
        _command(cut, f"--readmit={gone.pk}", "--apply")
    (line,) = [r.getMessage() for r in caplog.records if "readmitted" in r.getMessage()]
    for part in (cut.pk, gone.pk, "chat_transfer_group_ownership"):
        assert str(part) in line
    assert _write(api_client, gone, cut).status_code == 201
    assert _owner(cut) == "mate"
    _command(cut, f"--readmit={gone.pk}", "--apply")
    assert "nothing to do" in capsys.readouterr().out


@pytest.mark.django_db(transaction=True)
def test_handing_a_group_to_a_cut_off_person_takes_the_flag(people, api_client, cut, caplog):  # noqa: F811
    gone = people["gone"]
    with pytest.raises(CommandError):
        _command(cut, f"--owner={gone.pk}", "--apply")
    _command(cut, f"--owner={gone.pk}", "--readmit")
    assert _owner(cut) == "mate"
    with caplog.at_level("INFO"):
        _command(cut, f"--owner={gone.pk}", "--readmit", "--apply")
    assert "readmitted" in caplog.text
    assert (_owner(cut), _row(gone, cut).cut_seq) == ("gone", None)
    assert _write(api_client, gone, cut).status_code == 201


def test_the_command_refuses_what_it_cannot_mean(people, cut):  # noqa: F811
    for flags in (
        (), ("--readmit",), (f"--readmit={people['foreign'].pk}",),
        (f"--owner={people['mate'].pk}", f"--readmit={people['gone'].pk}"),
    ):
        with pytest.raises(CommandError):
            _command(cut, *flags, "--apply")
    direct = services.create_direct(owner=people["mate"], other_user_id=people["gone"].pk)
    with pytest.raises(CommandError):
        _command(direct, f"--readmit={people['gone'].pk}", "--apply")


# ── a line nobody can answer for ─────────────────────────────────────────


def test_a_line_beside_a_suspended_owner_reaches_nobody_unconfirmed(people, api_client):  # noqa: F811
    conv = _group(people, "mate", "gone")
    _say(conv, people["me"], "kept")
    suspend(people["me"])
    suspend(people["gone"])
    services.post_system_message(conv.pk, SECRET)
    assert _marks(conv) == {n: (1, True) for n in ("me", "mate", "gone")}
    for name in ("me", "mate", "gone"):
        assert _bodies(api_client, people[name], conv) == ["kept"]
    suspend(people["me"], on=False)
    cache.clear()
    for name in ("me", "mate"):
        assert _write(api_client, people[name], conv).status_code == 201
        assert SECRET in _bodies(api_client, people[name], conv)
    assert _bodies(api_client, people["gone"], conv) == ["kept"]
    assert _marks(conv)["gone"] == (1, False)


def test_a_line_with_no_owner_and_no_answer_reaches_nobody_unconfirmed(
    people, api_client  # noqa: F811
):
    conv = _group(people, "mate", "gone")
    _say(conv, people["me"], "kept")
    suspend(people["gone"])
    GONE[1](people)
    working = dict(_providers())
    silence_workspaces()
    services.post_system_message(conv.pk, SECRET)
    assert _marks(conv) == {n: (1, True) for n in ("mate", "gone")}
    assert _bodies(api_client, people["gone"], conv) == ["kept"]
    _providers().update(working)
    cache.clear()
    assert _bodies(api_client, people["gone"], conv) == ["kept"]
    assert SECRET in _bodies(api_client, people["mate"], conv)


def test_an_owner_nobody_confirmed_waits_like_the_others(people, api_client):  # noqa: F811
    conv = _group(people, "mate")
    _say(conv, people["me"], "kept")
    suspend(people["me"])
    working = dict(_providers())
    silence_workspaces()
    services.post_system_message(conv.pk, SECRET)
    _providers().update(working)
    cache.clear()
    assert _bodies(api_client, people["me"], conv) == ["kept"]
    assert _owner(conv) == "me"  # a provisional mark does not unseat them


def test_typing_in_a_read_only_group_marks_nobody(people):  # noqa: F811
    conv = _group(people, "mate")
    suspend(people["me"])
    cache.clear()
    services.announce_activity(conversation=conv, user=people["mate"], state="typing")
    assert set(_marks(conv).values()) == {(None, None)}


# ── a mark ends the subscription ─────────────────────────────────────────


@pytest.fixture
def kicks(monkeypatch):
    sent = []
    monkeypatch.setattr(
        realtime, "revoke_participant",
        lambda cid, uid, reason=None: sent.append((str(uid), reason)),
    )
    return sent


def _whoever(people, *names):  # noqa: F811
    return {(str(people[n].pk), realtime.KICK_WORKSPACE_BOUNDARY) for n in names}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("why", ["adrift", "outage", "half an answer"])
def test_every_mark_disconnects(people, kicks, why):  # noqa: F811
    from stapel_workspaces.models import Workspace

    other = Workspace.objects.create(name="C", slug="c", owner=people["me"])
    join(other, people["me"], role="owner")
    join(other, people["nobody"])
    conv = _group(people, "mate", "gone", "nobody")
    _say(conv, people["me"], "kept")
    kicks.clear()
    everybody = ("me", "mate", "gone", "nobody")
    if why == "adrift":
        suspend(people["me"])
    elif why == "outage":
        silence_workspaces()
    else:
        suspend(people["gone"])
        real = _providers()[boundary.CHECK_MEMBERSHIPS]

        def half(payload):
            if payload["workspace_id"] == str(other.pk):
                raise RuntimeError("slow")
            return real(payload)

        _providers()[boundary.CHECK_MEMBERSHIPS] = half
        everybody = ("gone", "nobody")
    services.post_system_message(conv.pk, "line")
    assert {n for n, mark in _marks(conv).items() if mark[0] is not None} == set(everybody)
    assert set(kicks) == _whoever(people, *everybody)


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_a_provisional_mark_ends_an_open_socket():
    from django.contrib.auth import get_user_model

    from .test_membership_recheck import _open
    from .test_realtime import _subscribed
    from .test_workspace_cutoff import _socket_world

    db = database_sync_to_async
    me, gone, conv = await db(_socket_world)()
    mate = await db(get_user_model().objects.get)(email="mate@x.com")
    sock = await _open(conv.pk, gone)
    await _subscribed(sock)
    await db(suspend)(gone)
    working = dict(_providers())
    silence_workspaces()
    await db(services.post_system_message)(conv.pk, SECRET)
    _providers().update(working)
    await db(presence.on_connect)(mate.pk)
    seen = []
    while True:
        event = await sock.communicator.receive_output(timeout=3)
        seen.append(event.get("text", ""))
        if event["type"] == "websocket.close":
            break
    assert str(mate.pk) not in "".join(seen) and SECRET not in "".join(seen)


# ── an answer about an owner who is not the owner any more ───────────────


@pytest.fixture
def transferred_meanwhile(people, monkeypatch):  # noqa: F811
    """"gone" is outside. While a writer's question is answered, an operator
    hands them the group."""
    join(people["theirs"], people["gone"])
    conv = _group(people, "mate", "gone")
    first = _say(conv, people["me"], "kept")
    _suspend_in(people["ours"], people["gone"])
    real, done = cutoff.ask, []

    def ask(*args, **kwargs):
        readers = real(*args, **kwargs)
        if not done:
            done.append(1)
            services.transfer_group_ownership(
                conversation=conv, new_owner_id=people["gone"].pk
            )
        return readers

    monkeypatch.setattr(cutoff, "ask", ask)
    return conv, first


def test_a_stale_answer_does_not_cut_the_new_owner(people, transferred_meanwhile):  # noqa: F811
    conv, _first = transferred_meanwhile
    services.post_system_message(conv.pk, "line")
    assert _owner(conv) == "gone"
    assert _marks(conv) == {"me": (1, False), "mate": (1, False), "gone": (None, None)}


@pytest.mark.parametrize("write", ["send", "edit", "delete"])
def test_nor_does_it_let_the_former_side_write(people, transferred_meanwhile, write):  # noqa: F811
    """The answer is asked for again, and it refuses the writer."""
    conv, first = transferred_meanwhile
    me = people["me"]
    with pytest.raises(services.BoundaryRefused):
        if write == "send":
            _say(conv, me, "late")
        elif write == "edit":
            services.edit_message(message=first, editor=me, body="late")
        else:
            services.delete_message(message=first, actor=me)
    first.refresh_from_db()
    assert (first.body, Message.objects.count(), _owner(conv)) == ("kept", 1, "gone")
    assert _row(people["gone"], conv).cut_seq is None


def test_an_answer_that_is_always_late_is_no_answer(people, monkeypatch):  # noqa: F811
    conv = _group(people, "mate", "gone")
    real, turn = cutoff.ask, []

    def ask(*args, **kwargs):
        readers = real(*args, **kwargs)
        turn.append(1)
        heir = people["mate" if len(turn) % 2 else "me"]
        services.transfer_group_ownership(conversation=conv, new_owner_id=heir.pk)
        return readers

    monkeypatch.setattr(cutoff, "ask", ask)
    with pytest.raises(boundary.WorkspaceCheckUnavailable):
        services.post_system_message(conv.pk, "line")
    assert not Message.objects.exists() and len(turn) == 3


def test_a_stale_yes_does_not_lift_under_the_next_owner(people, monkeypatch):  # noqa: F811
    me, gone, foreign = people["me"], people["gone"], people["foreign"]
    conv = _group(people, "mate", "gone")
    ConversationParticipant.objects.bulk_create(
        [ConversationParticipant(conversation=conv, user=foreign)]
    )
    suspend(gone)
    _say(conv, me, SECRET)
    suspend(gone, on=False)
    ConversationParticipant.objects.filter(user=foreign).update(
        cut_seq=None, cut_provisional=None
    )
    real, done = boundary.shared, []

    def answer(door, anchor, *args):
        found = real(door, anchor, *args)
        if not done:
            done.append(1)
            services.transfer_group_ownership(conversation=conv, new_owner_id=foreign.pk)
        return found

    monkeypatch.setattr(boundary, "shared", answer)
    with pytest.raises(boundary.WorkspaceCheckUnavailable):
        cutoff.lift(gone.pk, conv.pk)
    assert _row(gone, conv).cut_seq == 0


# ── presence in a closed room ────────────────────────────────────────────


def test_a_room_of_an_unregistered_type_gets_no_presence(people, settings, monkeypatch):  # noqa: F811
    sent = []
    monkeypatch.setattr(realtime, "_signal", lambda s, t, p: sent.append((s, t)))
    settings.STAPEL_CHAT = {"SUBJECT_TYPES": {"post": {}}}
    room, _made = services.open_subject_room(
        scope_key="", subject_type="post", subject_key="1", title="t", creator=people["me"]
    )
    services.room_participant(room, people["mate"])
    settings.STAPEL_CHAT = {"SUBJECT_TYPES": {}}
    presence.on_connect(people["mate"].pk)
    assert sent == []
