"""Who a conversation still reaches, with the workspace boundary on.

A group is anchored on its OWNER: a participant belongs while they share an
active workspace with the owner. A support thread is anchored on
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
- **A mark is asked about again on every read** by the person it bounds
  (:func:`lift`). Back inside, the whole interval becomes visible.

No answer is not a yes. A participant who writes into a group gets a 503. A
line nobody authored is stored, everybody unconfirmed is cut before it, and
their next confirmed read shows it. A support customer is never refused.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from django.db import transaction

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


@dataclass(frozen=True)
class Readers:
    """The answer for one conversation at one moment.

    ``outside`` are the participants (str ids) it does not reach now;
    ``answered`` is False when nobody could say, and ``outside`` then holds
    everybody who was not confirmed. ``live`` says whether a frame may go out
    now. ``writable`` is False for a group whose owner shares a workspace with
    nobody in it: read-only for everybody. ``last_seq`` is the journal's end
    read BEFORE asking: a mark is only lifted while nothing was written since,
    so an older answer never undoes a newer one.
    """

    governed: bool = False
    outside: frozenset = frozenset()
    answered: bool = True
    live: bool = True
    writable: bool = True
    last_seq: int = 0


EVERYBODY = Readers()


def kinds_in_force() -> list:
    """The conversation kinds whose participants can be cut off here."""
    kinds = []
    if boundary.rule_applies():
        kinds.append(ConversationKind.GROUP)
    if boundary.support_ruled():
        kinds.append(ConversationKind.SUPPORT)
    return kinds


def governs(conv: Conversation) -> bool:
    if conv.membership != Membership.EXPLICIT:
        return False
    if conv.kind == ConversationKind.GROUP:
        return boundary.rule_applies()
    return conv.kind == ConversationKind.SUPPORT and boundary.support_ruled()


def derive_owner(conversation_pk):
    """The user id a group with no stored owner is anchored on, or ``None``.

    Asked only while the boundary is in force, so an upgrade touches no row
    and a group is never read-only for lack of a column. The earliest
    participant still present: a group's creator is written first. Where the
    first rows carry one instant (an import), whichever of them wrote first.
    ``None``: nobody is present, or none of those wrote.

    Any of them is a safe anchor: whoever is named, the group reaches only
    people who share an active workspace with them.
    """
    rows = list(
        ConversationParticipant.objects.filter(
            conversation_id=conversation_pk, left_at__isnull=True
        ).order_by("created_at").values_list("user_id", "created_at")
    )
    first = [uid for uid, at in rows if at == rows[0][1]]
    if len(first) < 2:
        return first[0] if first else None
    return (
        Message.objects.filter(conversation_id=conversation_pk, sender_id__in=first)
        .order_by("seq").values_list("sender_id", flat=True).first()
    )


def owner_of(conv: Conversation):
    """``conv``'s owner id: the stored one, else :func:`derive_owner`."""
    return conv.owner_id if conv.owner_id is not None else derive_owner(conv.pk)


def ask(conv: Conversation) -> Readers:
    """Who ``conv`` reaches now. Never raises: see :class:`Readers`."""
    if not governs(conv):
        return EVERYBODY
    last_seq = Conversation.objects.values_list("last_seq", flat=True).get(pk=conv.pk)
    rows = ConversationParticipant.objects.filter(conversation_id=conv.pk)
    if conv.kind == ConversationKind.SUPPORT:
        operators = [
            str(uid) for uid in rows.filter(role=ParticipantRole.OPERATOR)
            .values_list("user_id", flat=True)
        ]
        try:
            return Readers(
                governed=True, outside=boundary.not_support(operators), last_seq=last_seq
            )
        except WorkspaceCheckUnavailable:
            # The customer is still served live; the operators reconnect.
            return Readers(
                governed=True, outside=frozenset(operators), answered=False,
                last_seq=last_seq,
            )
    everybody = {str(uid) for uid in rows.values_list("user_id", flat=True)}
    owner = owner_of(conv)
    if owner is None:
        return Readers(
            governed=True, outside=frozenset(everybody), writable=False, last_seq=last_seq
        )
    if conv.owner_id is None:
        # Kept, so the anchor does not move when they leave.
        Conversation.objects.filter(pk=conv.pk, owner__isnull=True).update(owner=owner)
    others = everybody - {str(owner)}
    try:
        out = boundary.outside(boundary.GROUP_MEMBERS, owner, others)
    except WorkspaceCheckUnavailable:
        return Readers(
            governed=True, outside=frozenset(others), answered=False, live=False,
            last_seq=last_seq,
        )
    return Readers(
        governed=True, outside=out, writable=not others or out != others,
        last_seq=last_seq,
    )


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
    journal's end now), a mark set earlier stays where it is, whoever is
    confirmed loses theirs."""
    if not readers.governed:
        return
    rows = ConversationParticipant.objects.filter(conversation_id=conversation_pk)
    if readers.answered and readers.last_seq == last_seq:
        rows.filter(cut_seq__isnull=False).exclude(user_id__in=readers.outside).update(
            cut_seq=None
        )
    rows.filter(user_id__in=readers.outside, cut_seq__isnull=True).update(cut_seq=last_seq)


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


def lift(user_id, conversation_id=None) -> None:
    """Ask again about every mark ``user_id`` carries (in one conversation, or in
    all of them) and remove those that no longer hold.

    Called before a read builds its queries. One indexed query for somebody
    without marks, one question for all their groups together. Raises
    :class:`WorkspaceCheckUnavailable`; the marks then stay.
    """
    kinds = kinds_in_force()
    if not kinds:
        return
    rows = ConversationParticipant.objects.filter(
        user_id=user_id, cut_seq__isnull=False, conversation__kind__in=kinds
    )
    if conversation_id is not None:
        rows = rows.filter(conversation_id=conversation_id)
    marked = list(
        rows.values_list(
            "pk", "conversation__kind", "conversation__owner_id", "role",
            "conversation_id", "conversation__last_seq",
        )
    )
    if not marked:
        return
    marked = [
        (pk, kind, derive_owner(conv_id) if owner is None and kind == ConversationKind.GROUP
         else owner, role, conv_id, last_seq)
        for pk, kind, owner, role, conv_id, last_seq in marked
    ]
    owners = {
        str(owner) for _pk, kind, owner, *_rest in marked
        if kind == ConversationKind.GROUP and owner is not None
    }
    # Sharing a workspace is mutual: one question about all the owners.
    away = boundary.outside(boundary.GROUP_MEMBERS, user_id, owners)
    operates = None
    for pk, kind, owner, role, conv_id, last_seq in marked:
        if kind == ConversationKind.GROUP:
            back = owner is not None and str(owner) not in away
        elif role != ParticipantRole.OPERATOR:
            back = True
        else:
            if operates is None:
                operates = not boundary.not_support([user_id])
            back = operates
        if not back:
            continue
        with transaction.atomic():
            conv = Conversation.objects.select_for_update().get(pk=conv_id)
            # Something was written since the question: its answer is newer.
            if conv.last_seq == last_seq:
                ConversationParticipant.objects.filter(pk=pk).update(cut_seq=None)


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
    there may no longer operate support, or nobody could say."""
    kinds = kinds_in_force()
    if not kinds or not conversation_ids:
        return set()
    rows = list(
        ConversationParticipant.objects.filter(
            conversation_id__in=list(conversation_ids),
            conversation__membership=Membership.EXPLICIT,
            conversation__kind__in=kinds,
        ).values_list("conversation_id", "conversation__kind", "user_id", "role", "cut_seq")
    )
    me = str(user_id)
    # A cut participant holds no subscription; the user's own cut silences them.
    silent = {cid for cid, _k, uid, _r, cut in rows if cut is not None and str(uid) == me}
    present = [
        (cid, kind, str(uid), role) for cid, kind, uid, role, cut in rows if cut is None
    ]
    members = {uid for _c, kind, uid, _r in present if kind == ConversationKind.GROUP}
    operators = {
        uid for _c, kind, uid, role in present
        if kind == ConversationKind.SUPPORT and role == ParticipantRole.OPERATOR
    }
    try:
        away = boundary.outside(boundary.PRESENCE, me, members)
        idle = boundary.not_support(operators)
    except WorkspaceCheckUnavailable:
        return silent | {cid for cid, *_rest in rows}
    for cid, kind, uid, role in present:
        if kind == ConversationKind.GROUP and uid in away:
            silent.add(cid)
        elif role == ParticipantRole.OPERATOR and uid in idle:
            silent.add(cid)
    return silent


__all__ = [
    "EVERYBODY",
    "Readers",
    "SIGNAL_ANSWER_S",
    "ask",
    "close_sockets",
    "cut_of",
    "derive_owner",
    "governs",
    "kinds_in_force",
    "lift",
    "lift_quietly",
    "may_signal",
    "owner_of",
    "refuse_writer",
    "remember",
    "silent_threads",
    "store",
]
