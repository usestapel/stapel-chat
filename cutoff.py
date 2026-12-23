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

The two halves that make it hold:

- **Every write asks first.** ``services._allocate_seq`` takes no journal
  position without a :class:`Readers`, and stores the cut in the same
  transaction, under the conversation's lock, before the new row exists. So a
  mark is always exactly the position before the first message withheld.
- **A mark is asked about again only when the person it bounds acts or reads**
  (:func:`lift`), at most once in :data:`LIFT_ANSWER_S`. Nobody else's message
  asks about them. Back inside, the whole interval becomes visible.

No answer is not a yes. A participant who writes into a group gets a 503. A
line nobody authored is stored, everybody unconfirmed is marked before it, and
their next confirmed read shows it. Such a mark is PROVISIONAL
(``cut_provisional``): it bounds reads like a cut, says nothing about the
person, and their next answer removes or confirms it where it stands. A support customer is never refused.

Removing a participant means deleting their row (erasure, a merged account, the
admin). Leaving a conversation hides it and changes nothing here.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from django.db import transaction
from django.db.models import Exists, F, OuterRef

from . import boundary
from .boundary import WorkspaceCheckUnavailable
from .models import (
    Conversation,
    ConversationKind,
    ConversationParticipant,
    Membership,
    Message,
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
    outside, so nobody is cut and nothing is sent.
    """

    governed: bool = False
    outside: frozenset = frozenset()
    answered: bool = True
    live: bool = True
    writable: bool = True
    anchored: bool = True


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


def _uncut(conversation_id):
    return ConversationParticipant.objects.filter(
        conversation_id=conversation_id, cut_seq__isnull=True
    )


def derive_owner(conversation_pk, leaving=None):
    """The user id a group whose owner is not known, or is gone, is anchored on.

    Chosen among the participants who are present (their row exists, whether or
    not they hid the thread) and not cut off; ``leaving`` is somebody whose row
    is about to go. Where earlier answers named workspaces shared with the
    owner so far (``via_workspace``), only people who were in one are
    considered, and of those the ones still active in it, if there are any. The
    earliest wins; rows of one instant (an import) are told apart by who wrote
    first.

    With nobody unmarked left, somebody marked provisionally may be chosen, on a
    yes only: they are an active member of a workspace this group's participants
    were last found in with the owner. Whoever makes them the owner lifts the
    mark (:func:`lift_provisional`).

    ``None``: nobody qualifies. Raises :class:`WorkspaceCheckUnavailable` when
    the choice needs an answer nobody gives.
    """
    rows = list(
        _uncut(conversation_pk).exclude(user_id=leaving)
        .order_by("created_at", "pk").values_list("user_id", "created_at", "via_workspace")
    )
    if not rows:
        return _provisional_heir(conversation_pk, leaving)
    met = {str(uid): via for uid, _at, via in rows if via}
    if met:
        rows = [row for row in rows if row[2]]
        if len(rows) > 1 and boundary.boundary_on():
            still = boundary.still_in(boundary.GROUP_MEMBERS, met)
            rows = [row for row in rows if str(row[0]) in still] or rows
    first = [uid for uid, at, _via in rows if at == rows[0][1]]
    if len(first) < 2:
        return first[0] if first else None
    wrote = (
        Message.objects.filter(conversation_id=conversation_pk, sender_id__in=first)
        .order_by("seq").values_list("sender_id", flat=True).first()
    )
    # Everybody in ``met`` was confirmed beside the same owner.
    return first[0] if wrote is None and met else wrote


def _provisional(conversation_id):
    return ConversationParticipant.objects.filter(
        conversation_id=conversation_id, cut_seq__isnull=False, cut_provisional=True
    )


def _provisional_heir(conversation_pk, leaving):
    rows = list(
        _provisional(conversation_pk).exclude(user_id=leaving)
        .order_by("created_at", "pk").values_list("user_id", "via_workspace")
    )
    places = {via for _uid, via in rows if via}
    if not places or not boundary.boundary_on():
        return None
    found = boundary.found_in(boundary.GROUP_MEMBERS, places, [uid for uid, _via in rows])
    return next((uid for uid, _via in rows if str(uid) in found), None)


def lift_provisional(conversation_pk, user_id) -> bool:
    """Remove ``user_id``'s mark if it is a provisional one: they are the
    group's owner from now on. True if there was one."""
    return bool(
        _provisional(conversation_pk).filter(user_id=user_id)
        .update(cut_seq=None, cut_provisional=None)
    )


def standing_owner(conversation_pk, owner_id):
    """``owner_id`` while that person holds an uncut row in the group; ``None``
    once they are gone (erased, removed, an id that names nobody)."""
    if owner_id is None or not _uncut(conversation_pk).filter(user_id=owner_id).exists():
        return None
    return owner_id


def owner_of(conv: Conversation):
    """``conv``'s owner id: the stored one while they are there, else
    :func:`derive_owner`."""
    return standing_owner(conv.pk, conv.owner_id) or derive_owner(conv.pk)


def ownerless(qs):
    """The groups of ``qs`` whose stored owner is missing or gone."""
    return qs.exclude(
        Exists(_uncut(OuterRef("pk")).filter(user_id=OuterRef("owner_id")))
    )


def anchor(conversation_pk, leaving=None):
    """The owner id a group is anchored on now. One that had to be derived is
    stored, marked as derived, so the anchor does not move with the next
    question. ``None`` = no candidate."""
    group = Conversation.objects.filter(pk=conversation_pk)
    for _attempt in range(3):
        stored = group.values_list("owner_id", flat=True).get()
        if str(stored) != str(leaving) and standing_owner(conversation_pk, stored):
            return stored
        found = derive_owner(conversation_pk, leaving)
        if found is None:
            return None
        with transaction.atomic():
            # Two at once, or a transfer: whoever stored first is the answer.
            if group.filter(
                **({"owner__isnull": True} if stored is None else {"owner_id": stored})
            ).update(owner_id=found, owner_derived=True):
                lift_provisional(conversation_pk, found)
                return found
    raise WorkspaceCheckUnavailable("the group's owner is being changed")


def hand_over(user_id) -> None:
    """Pass on every group ``user_id`` owns, before their data goes: while they
    are still known, only somebody who shares a workspace with them qualifies.
    With no such answer the group is left without an owner, and
    :func:`derive_owner` decides when it is next needed. Never raises."""
    owned = Conversation.objects.filter(
        owner_id=user_id, kind=ConversationKind.GROUP, membership=Membership.EXPLICIT
    )
    for pk in list(owned.values_list("pk", flat=True)):
        heirs = []
        if boundary.boundary_on():
            # The unmarked first, each half by age.
            rows = [
                row for half in (_uncut(pk), _provisional(pk))
                for row in half.exclude(user_id=user_id).order_by("created_at", "pk")
                .values_list("user_id", "via_workspace")
            ]
            try:
                inside = boundary.shared(
                    boundary.GROUP_MEMBERS, user_id, [uid for uid, _via in rows],
                    {str(uid): via for uid, via in rows},
                ).inside
            except WorkspaceCheckUnavailable as exc:
                inside = exc.known.inside if exc.known else {}
            _note_places(pk, rows, inside)
            heirs = [uid for uid, _via in rows if str(uid) in inside]
        with transaction.atomic():
            if owned.filter(pk=pk).update(
                owner_id=heirs[0] if heirs else None, owner_derived=True if heirs else None
            ) and heirs:
                lift_provisional(pk, heirs[0])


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
            return Readers(governed=True, outside=frozenset(operators | cut), answered=False)
    try:
        owner = anchor(conv.pk, leaving)
    except WorkspaceCheckUnavailable:
        return Readers(
            governed=True, outside=frozenset(cut), answered=False, live=False, anchored=False
        )
    adrift = Readers(
        governed=True, outside=frozenset(cut), live=False, writable=False, anchored=False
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
        known = exc.known or boundary.Shared()
        _report_outage(conv.pk, exc, len({via for _uid, via in others if via}))
        _note_places(conv.pk, others, known.inside)
        if known.moved:
            ConversationParticipant.objects.filter(
                conversation_id=conv.pk, user_id__in=known.moved
            ).update(via_workspace=None)
        if known.anchor_active:
            _cut_now(conv.pk, known.outside)
        return Readers(
            governed=True, answered=False, live=False,
            outside=frozenset({str(uid) for uid, _via in others} - set(known.inside) | cut),
        )
    # A mark takes two answers: the owner is a member somewhere, the participant
    # is in none of those places. An owner in no workspace says nothing about
    # anybody else.
    if not inside:
        return adrift
    _note_places(conv.pk, others, found.inside)
    return Readers(governed=True, outside=found.outside | cut)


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


def _cut_now(conversation_pk, people) -> None:
    """Cut ``people`` at the journal's end. What a question that ran out of time
    did establish is kept, so asking again has less left to ask."""
    if not people:
        return
    with transaction.atomic():
        end = Conversation.objects.select_for_update().get(pk=conversation_pk).last_seq
        ConversationParticipant.objects.filter(
            conversation_id=conversation_pk, user_id__in=people, cut_seq__isnull=True
        ).update(cut_seq=end, cut_provisional=False)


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


def store(conversation_pk, readers: Readers, last_seq: int) -> None:
    """Write the answer down: whoever is outside is cut at ``last_seq`` (the
    journal's end now), provisionally where nobody could say. A mark set earlier
    stays where it is; only :func:`lift` removes or confirms one."""
    if not readers.governed or not readers.outside:
        return
    ConversationParticipant.objects.filter(
        conversation_id=conversation_pk, user_id__in=readers.outside, cut_seq__isnull=True
    ).update(cut_seq=last_seq, cut_provisional=not readers.answered)


def close_sockets(conversation_pk, readers: Readers) -> None:
    """End the open subscriptions of everybody outside. The conversation's
    stream is shared, so this goes out before the frame they must not get."""
    from . import realtime

    if not readers.live:
        return
    for user_id in sorted(readers.outside):
        realtime.revoke_participant(
            conversation_pk, user_id, reason=realtime.KICK_WORKSPACE_BOUNDARY
        )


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


def may_signal(conv: Conversation, user) -> bool:
    """Whether ``user``'s typing or receipt may go out on ``conv``'s stream.
    Whoever is outside is cut and disconnected first."""
    if not governs(conv):
        return True
    from django.core.cache import cache

    if not cache.get(_signal_key(conv.pk)):
        readers = ask(conv)
        if not readers.answered:
            return False
        with transaction.atomic():
            end = Conversation.objects.select_for_update().get(pk=conv.pk).last_seq
            store(conv.pk, readers, end)
        close_sockets(conv.pk, readers)
        if not readers.writable:
            return False
        remember(conv.pk, readers)
    return not ConversationParticipant.objects.filter(
        conversation_id=conv.pk, user_id=user.pk, cut_seq__isnull=False
    ).exists()


def _lift_key(user_id, conversation_id) -> str:
    return f"stapel_chat:lift:{conversation_id}:{user_id}"


def _owners_of(groups: dict, unsure: set) -> dict:
    """``{conversation id: owner id}`` for ``groups`` (``{conversation id:
    stored owner id}``). One that needs an answer nobody gives goes to
    ``unsure``."""
    standing = set(
        ConversationParticipant.objects.filter(
            conversation_id__in=list(groups), cut_seq__isnull=True,
            user_id=F("conversation__owner_id"),
        ).values_list("conversation_id", flat=True)
    )
    owners = {}
    for conv_id, stored in groups.items():
        try:
            owners[conv_id] = stored if conv_id in standing else anchor(conv_id)
        except WorkspaceCheckUnavailable:
            unsure.add(conv_id)
    return owners


def lift(user_id, conversation_id=None) -> None:
    """Ask again about every mark ``user_id`` carries (in one conversation, or in
    all of them) and remove those that no longer hold.

    A group's mark goes only on a yes: they share an active workspace with the
    group's owner, and the owner is somebody else. No owner, or no answer, is
    not one. A "no" stands for :data:`LIFT_ANSWER_S`.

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
        conversation__membership=Membership.EXPLICIT,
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
    owners = _owners_of(
        {row[4]: row[2] for row in marked if row[1] == ConversationKind.GROUP}, asked_unsure
    )
    hints = {
        str(owners[row[4]]): row[6] for row in marked if owners.get(row[4]) is not None
    }
    inside, operates = {}, False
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
    except WorkspaceCheckUnavailable:
        asked_unsure |= {row[4] for row in marked}
    denied: dict = {}
    for pk, kind, _stored, role, conv_id, last_seq, _via, provisional in marked:
        if conv_id in asked_unsure:
            continue
        if kind == ConversationKind.GROUP:
            owner = owners[conv_id]
            back = owner is not None and str(owner) != str(user_id) and str(owner) in inside
        else:
            back = role != ParticipantRole.OPERATOR or operates
        if not back:
            if provisional:
                denied[pk] = owners.get(conv_id) if kind == ConversationKind.GROUP else None
            cache.set(keys[conv_id], True, timeout=LIFT_ANSWER_S)
            continue
        with transaction.atomic():
            conv = Conversation.objects.select_for_update().get(pk=conv_id)
            # Something was written since the question: its answer is newer.
            if conv.last_seq == last_seq:
                changes = {"cut_seq": None, "cut_provisional": None}
                if kind == ConversationKind.GROUP:
                    changes["via_workspace"] = inside[str(owner)]
                ConversationParticipant.objects.filter(pk=pk).update(**changes)
            else:
                unsure.add(conv_id)
    _confirm(user_id, denied, groups={row[0] for row in marked if row[4] in owners})
    for conv_id in asked_unsure:
        cache.set(keys[conv_id], False, timeout=LIFT_ANSWER_S)
    if unsure | asked_unsure:
        raise WorkspaceCheckUnavailable("a cut-off could not be asked about")


def _confirm(user_id, denied: dict, groups: set) -> None:
    """Make provisional marks (``{row pk: the group's owner}``) confirmed ones,
    where they stand. In a group that takes the second answer too: the owner is
    active somewhere. Without it the mark stays provisional; it bounds reads
    either way."""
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
    if sure:
        ConversationParticipant.objects.filter(
            pk__in=sure, cut_seq__isnull=False, cut_provisional=True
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
    # A cut participant holds no subscription; the user's own cut silences them.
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
    "Readers",
    "SIGNAL_ANSWER_S",
    "anchor",
    "ask",
    "close_sockets",
    "cut_of",
    "derive_owner",
    "forget",
    "governs",
    "hand_over",
    "kinds_in_force",
    "lift",
    "lift_provisional",
    "lift_quietly",
    "may_signal",
    "owner_of",
    "ownerless",
    "refuse_writer",
    "remember",
    "silent_threads",
    "standing_owner",
    "store",
]
