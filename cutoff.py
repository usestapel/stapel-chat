"""Who a conversation still reaches, with the workspace boundary on.

A group is anchored on its OWNER (:func:`anchor`): a participant belongs while
they share an active workspace with the owner. A support thread is anchored on
``SUPPORT_WORKSPACE_ID``: an operator belongs while they are an active member
of it, and the customer always does. Direct threads have no cut-off (writing
into one asks about the pair), rooms belong to their scope provider.

Somebody who no longer belongs is CUT OFF, and the conversation goes on without
them. ``ConversationParticipant.cut_seq`` holds the journal position they were
last entitled to, and every read is bounded by it
(:func:`stapel_chat.services.visible_messages`): their history stays, nothing
written or changed later reaches them.

What makes it hold:

- **Every write asks first.** ``services._allocate_seq`` takes no journal
  position without a :class:`Readers`, and stores the cut in the same
  transaction, under the conversation's lock, before the new row exists. So a
  mark is always exactly the position before the first message withheld.
- **Whoever is marked is disconnected** (:func:`_mark`).
- **A mark is asked about again only when the person it bounds acts or reads**
  (:func:`lift`), at most once in :data:`LIFT_ANSWER_S`. Nobody else's message
  asks about them. Back inside, the whole interval becomes visible.

No answer is not a yes. A participant who writes into a group gets a 503. A
line nobody authored is stored, everybody unconfirmed is marked before it, and
their next confirmed read shows it. Without an owner, or beside one who is in no
workspace, that is everybody. Such a mark is PROVISIONAL (``cut_provisional``):
it bounds reads like a cut, says nothing about the person, and their next answer
removes or confirms it where it stands. A support customer is never refused.

An answer is about one owner. It is stored only while they still are the owner
(:func:`store`), and a confirmed mark does not go with them: it stays, for an
operator to lift (:func:`seat_owner`).

Removing a participant means deleting their row (erasure, a merged account, the
admin). Leaving a conversation hides it and changes nothing here.
"""
from __future__ import annotations

import functools
import logging
from dataclasses import dataclass

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q

from . import boundary
from .boundary import WorkspaceCheckUnavailable
from .models import (
    Conversation,
    ConversationKind,
    ConversationParticipant,
    Membership,
    ParticipantRole,
)

logger = logging.getLogger(__name__)

#: Seconds typing and receipts in one conversation go out on the last answer.
#: They carry no text, and one message brings a receipt from every reader:
#: asking per receipt would cost more than the message did. Nothing stored or
#: readable ever rests on it.
SIGNAL_ANSWER_S = 5

#: Seconds a cut-off participant's last "still outside" (or "nobody could say")
#: stands before their next act or read asks again.
LIFT_ANSWER_S = 5

#: Times a write asks again because the group's owner changed under its answer.
ATTEMPTS = 3

#: Seconds between two warnings about one group nobody can answer for.
OUTAGE_LOG_S = 60


@dataclass(frozen=True)
class Readers:
    """The answer for one conversation at one moment.

    ``outside`` are the participants (str ids) it does not reach now, whoever
    was cut off before included; ``answered`` is False when nobody could say,
    and ``outside`` then holds everybody who was not confirmed. ``live`` says
    whether a frame may go out now. ``writable`` is False for a group that is
    read-only for everybody. ``anchored`` is False for a group without an owner,
    or whose owner is active in no workspace: nobody can be told inside from
    outside, so everybody is ``outside`` and nothing is sent.

    ``provisional`` says the marks this answer leaves are provisional: nobody
    could say, or the owner was chosen by this very question. ``owner_id`` is
    the group's stored owner it was given for; :func:`store` takes it for no
    other.
    """

    governed: bool = False
    outside: frozenset = frozenset()
    answered: bool = True
    live: bool = True
    writable: bool = True
    anchored: bool = True
    provisional: bool = False
    owner_id: object = None


class StaleAnswer(Exception):
    """The group's owner changed after the question (:func:`asks_again`)."""


EVERYBODY = Readers()


def kinds_in_force() -> list:
    """The conversation kinds whose participants can be cut off here."""
    kinds = []
    if boundary.boundary_on():
        kinds.append(ConversationKind.GROUP)
    if boundary.support_ruled():
        kinds.append(ConversationKind.SUPPORT)
    return kinds


def governs(conv: Conversation) -> bool:
    if conv.membership != Membership.EXPLICIT:
        return False
    if conv.kind == ConversationKind.GROUP:
        return boundary.boundary_on()
    return conv.kind == ConversationKind.SUPPORT and boundary.support_ruled()


#: A row whose person may own the group: unmarked, or marked with no answer
#: about them. A confirmed mark, under this owner or an earlier one, excludes.
_MAY_OWN = Q(cut_seq__isnull=True) | Q(cut_provisional=True)


def _may_own(conversation_id):
    return ConversationParticipant.objects.filter(_MAY_OWN, conversation_id=conversation_id)


def _by_age(conversation_pk, leaving=None) -> list:
    """``(user id, remembered workspace)`` of whoever may own the group, the
    unmarked first, each half by age."""
    rows = list(
        _may_own(conversation_pk).exclude(user_id=leaving)
        .order_by("created_at", "pk").values_list("user_id", "via_workspace", "cut_seq")
    )
    rows.sort(key=lambda row: row[2] is not None)  # stable
    return [(uid, via) for uid, via, _mark in rows]


def derive_owner(conversation_pk, leaving=None):
    """The heir of a group whose owner is not known, or is gone; ``leaving`` is
    somebody whose row is about to go.

    An heir takes a yes: they are an active member, now, of a workspace this
    group's participants were last found in with the owner (``via_workspace``).
    That is asked about a single candidate too. The unmarked come before the
    provisionally marked, the earliest first (their row exists, whether or not
    they hid the thread). Nobody with a confirmed mark is considered.

    ``None``: nobody qualifies, or nothing is remembered. An operator decides.
    Raises :class:`WorkspaceCheckUnavailable` when nobody answers.
    """
    rows = _by_age(conversation_pk, leaving)
    places = {via for _uid, via in rows if via}
    if not places or not boundary.boundary_on():
        return None
    found = boundary.found_in(boundary.GROUP_MEMBERS, places, [uid for uid, _via in rows])
    return next((uid for uid, _via in rows if str(uid) in found), None)


def seat_owner(conversation_pk, user_id, *, was, derived: bool) -> bool:
    """Make ``user_id`` the owner, if the stored one still is ``was`` and they
    may own the group. False: somebody was faster, nothing is stored.

    Their provisional mark goes. A confirmed mark was set beside the owner who
    was, and so was everything it withholds: it is closed to :func:`lift`
    (``cut_provisional`` null), and only an operator readmits. Nobody else's
    mark changes here.
    """
    with transaction.atomic():
        conv = Conversation.objects.select_for_update().get(pk=conversation_pk)
        rows = ConversationParticipant.objects.filter(conversation_id=conversation_pk)
        if conv.owner_id != was or not rows.filter(_MAY_OWN, user_id=user_id).exists():
            return False
        Conversation.objects.filter(pk=conversation_pk).update(
            owner_id=user_id, owner_derived=derived
        )
        if was != user_id:
            rows.filter(cut_seq__isnull=False, cut_provisional=False).update(
                cut_provisional=None
            )
        rows.filter(user_id=user_id).update(cut_seq=None, cut_provisional=None)
        transaction.on_commit(lambda: forget(conversation_pk))
    return True


def standing_owner(conversation_pk, owner_id):
    """``owner_id`` while that person's row is in the group and carries no
    confirmed mark; ``None`` once they are gone (erased, removed, an id that
    names nobody)."""
    if owner_id is None or not _may_own(conversation_pk).filter(user_id=owner_id).exists():
        return None
    return owner_id


def owner_of(conv: Conversation):
    """``conv``'s owner id: the stored one while they stand, else
    :func:`derive_owner`."""
    return standing_owner(conv.pk, conv.owner_id) or derive_owner(conv.pk)


def ownerless(qs):
    """The groups of ``qs`` whose stored owner is missing or gone."""
    return qs.exclude(
        Exists(_may_own(OuterRef("pk")).filter(user_id=OuterRef("owner_id")))
    )


def _stored_owner(conversation_pk):
    return Conversation.objects.filter(pk=conversation_pk).values_list(
        "owner_id", flat=True
    ).get()


def _anchor(conversation_pk, leaving=None) -> tuple:
    """``(owner id or None, whether this call chose them)``."""
    for _attempt in range(ATTEMPTS):
        stored = _stored_owner(conversation_pk)
        if str(stored) != str(leaving) and standing_owner(conversation_pk, stored):
            return stored, False
        found = derive_owner(conversation_pk, leaving)
        if found is None:
            return None, False
        # Two at once, or a transfer: whoever stored first is the answer.
        if seat_owner(conversation_pk, found, was=stored, derived=True):
            return found, True
    raise WorkspaceCheckUnavailable("the group's owner is being changed")


def anchor(conversation_pk, leaving=None):
    """The owner id a group is anchored on now. One that had to be derived is
    stored, marked as derived, so the anchor does not move with the next
    question. ``None`` = no candidate."""
    return _anchor(conversation_pk, leaving)[0]


def hand_over(user_id) -> None:
    """Pass on every group ``user_id`` owns, before their data goes: while they
    are still known, only somebody who shares a workspace with them qualifies.
    With no such answer the group is left without an owner, and
    :func:`derive_owner` decides when it is next needed. Never raises."""
    owned = Conversation.objects.filter(
        owner_id=user_id, kind=ConversationKind.GROUP, membership=Membership.EXPLICIT
    )
    for pk, owner_id in list(owned.values_list("pk", "owner_id")):
        heir = None
        if boundary.boundary_on():
            rows = _by_age(pk, user_id)
            try:
                inside = boundary.shared(
                    boundary.GROUP_MEMBERS, user_id, [uid for uid, _via in rows],
                    {str(uid): via for uid, via in rows},
                ).inside
            except WorkspaceCheckUnavailable as exc:
                inside = exc.known.inside if exc.known else {}
            _note_places(pk, rows, inside)
            heir = next((uid for uid, _via in rows if str(uid) in inside), None)
        if heir is None or not seat_owner(pk, heir, was=owner_id, derived=True):
            owned.filter(pk=pk).update(owner_id=None, owner_derived=None)


def _note_places(conversation_pk, rows, inside: dict) -> None:
    """Remember the workspace each person was found in (``rows`` are ``(user
    id, the one remembered so far)``): the next question asks there first."""
    moved: dict = {}
    for uid, via in rows:
        found = inside.get(str(uid))
        if found and found != via:
            moved.setdefault(found, []).append(uid)
    for workspace_id, people in moved.items():
        ConversationParticipant.objects.filter(
            conversation_id=conversation_pk, user_id__in=people
        ).update(via_workspace=workspace_id)


def ask(conv: Conversation, author=None, leaving=None) -> Readers:
    """Who ``conv`` reaches now. Nobody already cut off is asked about, except
    ``author``, whoever is acting. ``leaving`` is being erased and is no owner.

    An outage is an answer (see :class:`Readers`), except about the author's own
    mark, where :class:`WorkspaceCheckUnavailable` is raised.
    """
    if not governs(conv):
        return EVERYBODY
    if author is not None:
        lift(author.pk, conv.pk)
    rows = list(
        ConversationParticipant.objects.filter(conversation_id=conv.pk)
        .values_list("user_id", "role", "cut_seq", "via_workspace")
    )
    cut = {str(uid) for uid, _role, mark, _via in rows if mark is not None}
    if author is not None and str(author.pk) in cut:
        return Readers(governed=True, outside=frozenset(cut))
    if conv.kind == ConversationKind.SUPPORT:
        operators = {
            str(uid) for uid, role, mark, _via in rows
            if role == ParticipantRole.OPERATOR and mark is None
        }
        try:
            return Readers(governed=True, outside=boundary.not_support(operators) | cut)
        except WorkspaceCheckUnavailable:
            # The customer is still served live; the operators reconnect.
            return Readers(governed=True, outside=frozenset(operators | cut), answered=False,
                           provisional=True)
    everybody = frozenset(str(uid) for uid, _role, _mark, _via in rows)
    stored = _stored_owner(conv.pk)
    try:
        owner, chosen = _anchor(conv.pk, leaving)
    except WorkspaceCheckUnavailable:
        return Readers(
            governed=True, outside=everybody, answered=False, live=False, anchored=False,
            provisional=True, owner_id=stored,
        )
    adrift = Readers(
        governed=True, outside=everybody, live=False, writable=False, anchored=False,
        provisional=True, owner_id=stored if owner is None else owner,
    )
    if owner is None:
        return adrift
    others = [
        (uid, via) for uid, _role, mark, via in rows if mark is None and uid != owner
    ]
    try:
        found = boundary.shared(
            boundary.GROUP_MEMBERS, owner, [uid for uid, _via in others],
            {str(uid): via for uid, via in others},
        )
        inside = found.anchor_active and (
            bool(others) or bool(boundary.active(boundary.GROUP_MEMBERS, [owner]))
        )
    except WorkspaceCheckUnavailable as exc:
        known = exc.known or boundary.Shared(anchor_active=False)
        _report_outage(conv.pk, exc, len({via for _uid, via in others if via}))
        _note_places(conv.pk, others, known.inside)
        if known.moved:
            ConversationParticipant.objects.filter(
                conversation_id=conv.pk, user_id__in=known.moved
            ).update(via_workspace=None)
        unconfirmed = {str(uid) for uid, _via in others} - set(known.inside)
        if not known.anchor_active:
            unconfirmed.add(str(owner))
        elif not chosen:
            _cut_now(conv.pk, known.outside, owner)
        return Readers(
            governed=True, answered=False, live=False, provisional=True, owner_id=owner,
            outside=frozenset(unconfirmed | cut),
        )
    # A mark takes two answers: the owner is a member somewhere, the participant
    # is in none of those places. An owner in no workspace says nothing about
    # anybody else.
    if not inside:
        return adrift
    _note_places(conv.pk, others, found.inside)
    return Readers(
        governed=True, outside=found.outside | cut, provisional=chosen, owner_id=owner
    )


def _report_outage(conversation_pk, exc, remembered: int) -> None:
    """One line per conversation in :data:`OUTAGE_LOG_S`: which group is
    unavailable, and what one attempt has to ask at least."""
    from django.core.cache import cache

    if cache.add(f"stapel_chat:outage:{conversation_pk}", True, timeout=OUTAGE_LOG_S):
        logger.warning(
            "stapel_chat: group %s takes no messages now, its participants could not "
            "be confirmed (%s). Every attempt asks about %s remembered workspace(s) "
            "within WORKSPACE_TIMEOUT_S; raise it if this repeats while workspaces "
            "is up.", conversation_pk, exc, remembered,
        )


def _mark(conversation_pk, people, seq: int, *, provisional: bool) -> None:
    """The one place a mark is written: whoever of ``people`` has none is cut at
    ``seq``. Their open subscriptions end on commit, ahead of any frame about
    what is written next, so a marked participant holds none. Call it with the
    conversation locked."""
    rows = ConversationParticipant.objects.filter(
        conversation_id=conversation_pk, user_id__in=people, cut_seq__isnull=True
    )
    marked = sorted(str(uid) for uid in rows.values_list("user_id", flat=True))
    if marked:
        rows.update(cut_seq=seq, cut_provisional=provisional)
        transaction.on_commit(lambda: _disconnect(conversation_pk, marked))


def _cut_now(conversation_pk, people, owner) -> None:
    """Cut ``people`` at the journal's end, unless ``owner`` is the owner no
    more. What a question that ran out of time did establish is kept, so asking
    again has less left to ask."""
    if not people:
        return
    with transaction.atomic():
        conv = Conversation.objects.select_for_update().get(pk=conversation_pk)
        if conv.owner_id == owner:
            _mark(conversation_pk, people, conv.last_seq, provisional=False)


def refuse_writer(conv: Conversation, readers: Readers, user) -> None:
    """Raise unless ``user`` may write into ``conv`` now."""
    if not readers.governed or user is None:
        return
    from .services import BoundaryRefused

    is_out = str(user.pk) in readers.outside
    if not readers.answered and (is_out or conv.kind == ConversationKind.GROUP):
        raise WorkspaceCheckUnavailable("the participants could not be confirmed")
    if is_out or not readers.writable:
        raise BoundaryRefused()


def store(conv: Conversation, readers: Readers, last_seq: int) -> None:
    """Write the answer down: whoever is outside is cut at ``last_seq`` (the
    journal's end now). A mark set earlier stays where it is; only :func:`lift`
    removes or confirms one. ``conv`` is the locked row: an answer given for
    another owner than it names raises :class:`StaleAnswer`."""
    if not readers.governed:
        return
    if conv.kind == ConversationKind.GROUP and conv.owner_id != readers.owner_id:
        raise StaleAnswer
    if readers.outside:
        _mark(conv.pk, readers.outside, last_seq, provisional=readers.provisional)


def asks_again(func):
    """For a function that asks and then stores the answer: a
    :class:`StaleAnswer` rolled its transaction back, so it runs again from the
    question, :data:`ATTEMPTS` times at most."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        for _attempt in range(ATTEMPTS):
            try:
                return func(*args, **kwargs)
            except StaleAnswer:
                continue
        raise WorkspaceCheckUnavailable("the group's owner is being changed")

    return wrapper


def _disconnect(conversation_pk, user_ids) -> None:
    from . import realtime

    for user_id in user_ids:
        realtime.revoke_participant(
            conversation_pk, user_id, reason=realtime.KICK_WORKSPACE_BOUNDARY
        )


def close_sockets(conversation_pk, readers: Readers) -> None:
    """End the open subscriptions of everybody outside, those marked before
    included: a subscription admitted while the mark was being written missed
    :func:`_mark`'s. The conversation's stream is shared, so this goes out
    before the frame they must not get."""
    _disconnect(conversation_pk, sorted(readers.outside))


def _signal_key(conversation_pk) -> str:
    return f"stapel_chat:cutoff:{conversation_pk}"


def remember(conversation_pk, readers: Readers) -> None:
    """Let signals in this conversation use this answer for a moment."""
    from django.core.cache import cache

    if readers.governed and readers.answered:
        cache.set(_signal_key(conversation_pk), True, timeout=SIGNAL_ANSWER_S)


def forget(conversation_pk) -> None:
    """The next signal asks: the group's owner changed."""
    from django.core.cache import cache

    cache.delete(_signal_key(conversation_pk))


@asks_again
def may_signal(conv: Conversation, user) -> bool:
    """Whether ``user``'s typing or receipt may go out on ``conv``'s stream.
    Whoever is outside is cut and disconnected first."""
    if not governs(conv):
        return True
    from django.core.cache import cache

    if not cache.get(_signal_key(conv.pk)):
        readers = ask(conv)
        if not readers.answered or not readers.writable:
            return False  # nothing is stored, so nobody has to be marked
        with transaction.atomic():
            locked = Conversation.objects.select_for_update().get(pk=conv.pk)
            store(locked, readers, locked.last_seq)
        remember(conv.pk, readers)
    return not ConversationParticipant.objects.filter(
        conversation_id=conv.pk, user_id=user.pk, cut_seq__isnull=False
    ).exists()


def _lift_key(user_id, conversation_id) -> str:
    return f"stapel_chat:lift:{conversation_id}:{user_id}"


def _owners_of(groups: dict, unsure: set, chosen: set) -> dict:
    """``{conversation id: owner id}`` for ``groups`` (``{conversation id:
    stored owner id}``). One that needs an answer nobody gives goes to
    ``unsure``, one whose owner this call chose to ``chosen``."""
    standing = set(
        ConversationParticipant.objects.filter(
            _MAY_OWN, conversation_id__in=list(groups),
            user_id=F("conversation__owner_id"),
        ).values_list("conversation_id", flat=True)
    )
    owners = {}
    for conv_id, stored in groups.items():
        try:
            owners[conv_id], new = (
                (stored, False) if conv_id in standing else _anchor(conv_id)
            )
            if new:
                chosen.add(conv_id)
        except WorkspaceCheckUnavailable:
            unsure.add(conv_id)
    return owners


def lift(user_id, conversation_id=None) -> None:
    """Ask again about every mark ``user_id`` carries (in one conversation, or in
    all of them) and remove those that no longer hold.

    A group's mark goes only on a yes: they share an active workspace with the
    group's owner, or they are the owner (whose mark is provisional) and active
    in one. No owner, or no answer, is not one. A confirmed mark from under an
    earlier owner is not asked about. A "no" stands for :data:`LIFT_ANSWER_S`,
    and confirms nothing beside an owner this call chose.

    Called before a read builds its queries. One indexed query for somebody
    without marks, one question for all their groups together. Raises
    :class:`WorkspaceCheckUnavailable`; the marks then stay.
    """
    from django.core.cache import cache

    kinds = kinds_in_force()
    if not kinds:
        return
    rows = ConversationParticipant.objects.filter(
        user_id=user_id, cut_seq__isnull=False, conversation__kind__in=kinds,
        conversation__membership=Membership.EXPLICIT, cut_provisional__isnull=False,
    )
    if conversation_id is not None:
        rows = rows.filter(conversation_id=conversation_id)
    marked = list(
        rows.values_list(
            "pk", "conversation__kind", "conversation__owner_id", "role",
            "conversation_id", "conversation__last_seq", "via_workspace", "cut_provisional",
        )
    )
    if not marked:
        return
    keys = {row[4]: _lift_key(user_id, row[4]) for row in marked}
    recent = cache.get_many(keys.values())
    # True = still outside, False = nobody could say.
    unsure = {cid for cid, key in keys.items() if recent.get(key) is False}
    marked = [row for row in marked if keys[row[4]] not in recent]
    asked_unsure: set = set()
    chosen: set = set()
    owners = _owners_of(
        {row[4]: row[2] for row in marked if row[1] == ConversationKind.GROUP},
        asked_unsure, chosen,
    )
    hints = {
        str(owners[row[4]]): row[6] for row in marked if owners.get(row[4]) is not None
    }
    inside, operates, owns = {}, False, frozenset()
    try:
        # Sharing a workspace is mutual: one question about all the owners.
        inside = boundary.shared(
            boundary.GROUP_MEMBERS, user_id, [o for o in owners.values() if o is not None],
            hints,
        ).inside
        if any(
            row[1] == ConversationKind.SUPPORT and row[3] == ParticipantRole.OPERATOR
            for row in marked
        ):
            operates = not boundary.not_support([user_id])
        if any(str(owner) == str(user_id) for owner in owners.values()):
            owns = boundary.active(boundary.GROUP_MEMBERS, [user_id])
    except WorkspaceCheckUnavailable:
        asked_unsure |= {row[4] for row in marked}
    denied: dict = {}
    for pk, kind, _stored, role, conv_id, last_seq, _via, provisional in marked:
        if conv_id in asked_unsure:
            continue
        if kind == ConversationKind.GROUP:
            owner = str(owners[conv_id])
            back = owner in (owns if owner == str(user_id) else inside)
        else:
            back = role != ParticipantRole.OPERATOR or operates
        if not back and conv_id in chosen:
            continue  # asked again by their next act
        if not back:
            if provisional:
                denied[pk] = owners.get(conv_id) if kind == ConversationKind.GROUP else None
            cache.set(keys[conv_id], True, timeout=LIFT_ANSWER_S)
            continue
        with transaction.atomic():
            conv = Conversation.objects.select_for_update().get(pk=conv_id)
            # Something was written since the question: its answer is newer. Or
            # it was about somebody who owns the group no more.
            if conv.last_seq == last_seq and (
                kind != ConversationKind.GROUP or conv.owner_id == owners[conv_id]
            ):
                changes = {"cut_seq": None, "cut_provisional": None}
                if kind == ConversationKind.GROUP and owner in inside:
                    changes["via_workspace"] = inside[owner]
                # Not one that a change of owner closed meanwhile.
                ConversationParticipant.objects.filter(
                    pk=pk, cut_provisional=provisional
                ).update(**changes)
            else:
                unsure.add(conv_id)
    _confirm(user_id, denied, groups={row[0]: row[4] for row in marked if row[4] in owners})
    for conv_id in asked_unsure:
        cache.set(keys[conv_id], False, timeout=LIFT_ANSWER_S)
    if unsure | asked_unsure:
        raise WorkspaceCheckUnavailable("a cut-off could not be asked about")


def _confirm(user_id, denied: dict, groups: dict) -> None:
    """Make provisional marks (``{row pk: the group's owner}``) confirmed ones,
    where they stand. In a group that takes the second answer too: the owner is
    active somewhere. Without it the mark stays provisional; it bounds reads
    either way. ``groups`` maps a group's row to its conversation: an answer
    about an owner who is not the owner any more confirms nothing."""
    asked = {
        owner for pk, owner in denied.items()
        if pk in groups and owner is not None and str(owner) != str(user_id)
    }
    try:
        active = boundary.active(boundary.GROUP_MEMBERS, asked) if asked else frozenset()
    except WorkspaceCheckUnavailable:
        active = frozenset()
    sure = [
        pk for pk, owner in denied.items()
        if pk not in groups or (owner in asked and str(owner) in active)
    ]
    for pk in sure:
        with transaction.atomic():
            if pk in groups and Conversation.objects.select_for_update().filter(
                pk=groups[pk], owner_id=denied[pk]
            ).first() is None:
                continue
            ConversationParticipant.objects.filter(
                pk=pk, cut_seq__isnull=False, cut_provisional=True
            ).update(cut_provisional=False)


def lift_quietly(user_id, conversation_id=None) -> None:
    """:func:`lift` for a page: with no answer the marks stay and the page
    shows the history up to them."""
    try:
        lift(user_id, conversation_id)
    except WorkspaceCheckUnavailable:
        logger.info("stapel_chat: cut-offs of %s not re-checked", user_id)


def cut_of(participant, conv: Conversation | None = None):
    """``participant``'s ceiling on ``rev_seq``, or ``None``. A mark counts
    only while the rule that set it is in force."""
    if participant is None or participant.cut_seq is None:
        return None
    return participant.cut_seq if governs(conv or participant.conversation) else None


def silent_threads(conversation_ids, user_id) -> set:
    """Those of ``conversation_ids`` in which ``user_id`` coming online is told
    to nobody: somebody on the stream shares no workspace with them, somebody
    there may no longer operate support, or nobody could say. A stream has one
    frame for all its subscribers, in a room as well."""
    together = boundary.boundary_on()
    ruled = boundary.support_ruled()
    if not conversation_ids or not (together or ruled):
        return set()
    rows = list(
        ConversationParticipant.objects.filter(conversation_id__in=list(conversation_ids))
        .values_list("conversation_id", "conversation__kind", "user_id", "role", "cut_seq")
    )
    me, kinds = str(user_id), kinds_in_force()
    # A marked participant holds no subscription (_mark ends them); the user's own cut silences them.
    away = {
        (cid, str(uid)) for cid, kind, uid, _r, cut in rows if cut is not None and kind in kinds
    }
    silent = {cid for cid, uid in away if uid == me}
    present = [
        (cid, kind, str(uid), role) for cid, kind, uid, role, _cut in rows
        if (cid, str(uid)) not in away
    ]
    operators = {
        uid for _c, kind, uid, role in present
        if ruled and kind == ConversationKind.SUPPORT and role == ParticipantRole.OPERATOR
    }
    try:
        apart = boundary.outside(
            boundary.PRESENCE, me, {uid for _c, _k, uid, _r in present} if together else ()
        )
        idle = boundary.not_support(operators)
    except WorkspaceCheckUnavailable:
        return {cid for cid, *_rest in rows}
    for cid, _kind, uid, role in present:
        if uid in apart or (role == ParticipantRole.OPERATOR and uid in idle):
            silent.add(cid)
    return silent


__all__ = [
    "EVERYBODY",
    "LIFT_ANSWER_S",
    "OUTAGE_LOG_S",
    "ATTEMPTS",
    "Readers",
    "SIGNAL_ANSWER_S",
    "StaleAnswer",
    "anchor",
    "ask",
    "asks_again",
    "close_sockets",
    "cut_of",
    "derive_owner",
    "forget",
    "governs",
    "hand_over",
    "kinds_in_force",
    "lift",
    "lift_quietly",
    "may_signal",
    "owner_of",
    "ownerless",
    "refuse_writer",
    "remember",
    "seat_owner",
    "silent_threads",
    "standing_owner",
    "store",
]
