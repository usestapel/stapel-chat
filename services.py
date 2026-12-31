"""Domain services for stapel-chat.

The generic messaging core: conversation creation (direct is idempotent by
participant pair), the transactional send path (allocate a monotonic ``seq``,
persist the row and emit ``chat.message`` in one transaction), read markers and
unread counts, and the support lifecycle (queue → assign → resolve → reopen)
built on the same model.

Ordering + delivery contract: every message carries a per-conversation ``seq``
allocated under a row lock from ``Conversation.last_seq`` (strictly monotonic;
edits and deletes advance the same counter, so it is not gapless).
The ``chat.message`` emit is written into the outbox inside the same
transaction as the row (mutate_and_emit), so a subscriber never sees an event
for a message that did not commit. Realtime fan-out to the Channels group is
scheduled ``on_commit`` and is best-effort — clients that miss it replay from
the durable rows by ``seq``.
"""
from __future__ import annotations

import datetime
import logging
import re
import uuid

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import (
    BigIntegerField,
    Case,
    Count,
    DateTimeField,
    Exists,
    F,
    IntegerField,
    Max,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.utils import timezone
from stapel_core.comm import mutate_and_emit

from . import realtime
from .authorize import (
    ACTION_ADD,
    ACTION_OPEN,
    ACTION_SEND,
    DirectContext,
    max_group_participants,
    may_reach,
)
from . import boundary, cutoff, gate
from .boundary import WorkspaceCheckUnavailable  # noqa: F401
from .activity import resolve_activity
from .attachments import prepare_attachments
# Re-exported deliberately: every caller catches this module's refusals as
# `services.X`, and a view that had to import three modules to handle one send
# would grow a fourth the next time a seam moved.
from .blocks import BlockCheckUnavailable, blocked_pairs  # noqa: F401
from .listing import (  # noqa: F401
    SYSTEM_MARKER_LEFT,
    SYSTEM_MARKER_ROOM_CLOSED,
    SYSTEM_MARKER_ROOM_REOPENED,
    SYSTEM_MARKER_SUPPORT_ASSIGNED,
    SYSTEM_MARKER_SUPPORT_REOPENED,
    SYSTEM_MARKER_SUPPORT_RESOLVED,
    is_library_line,
    is_listed,
    listed,
)
from .subjects import UnknownSubjectType, resolve_subject_type  # noqa: F401
from .models import (
    Conversation,
    ConversationKind,
    ConversationParticipant,
    Message,
    Membership,
    MessageKind,
    ParticipantRole,
    RoomState,
    SupportStatus,
    _direct_key,
    _room_key,
)

logger = logging.getLogger(__name__)

#: Cap on seq-allocation retries. select_for_update serializes senders on a real
#: DB (one retry at most); the retry loop is the backstop for backends without
#: row locking, where the (conversation, seq) unique constraint catches a race.
_MAX_SEQ_RETRIES = 8


# CDN claims: `Message.attachments` is a `CdnRefListField`, so every write of
# a message (send, tombstone, erasure, move, cascade) claims or releases its
# media on commit by construction (stapel_core.django.cdn.claims). Nothing here
# publishes a claim; never write `attachments` / `deleted_at` with
# `QuerySet.update()` — use `stapel_core.django.cdn.claims.update`.


class ChatError(Exception):
    """Base for service-layer refusals mapped to error responses by views."""


class AlreadyAssigned(ChatError):
    """A support conversation is already assigned to a different operator."""


class NotSupport(ChatError):
    """A support-only operation was attempted on a direct/group conversation."""


class InvalidReply(ChatError):
    """reply_to points at a message that is not in this conversation."""


class NotAuthor(ChatError):
    """Only a message's own author may edit or delete it."""


class MessageGone(ChatError):
    """The message is already a tombstone — there is nothing left to change."""


class ConversationNotFound(LookupError):
    """No such conversation.

    A ``LookupError``, matching :class:`MessageNotFound` and for the same
    reason: a caller on the other end of the bus has to be able to tell "the
    thing you named is gone" (nothing will fix it, stop retrying) from "I
    could not answer" (retry). A comm Function that returned a quiet no-op for
    an unknown id would make a service that lost its thread reference look
    exactly like one whose writes are landing.
    """


class MessageNotFound(LookupError):
    """No such message — or nothing left of it.

    A ``LookupError``, which is the documented contract of the
    ``*.moderation_content`` family: an external moderation module tells
    "the target is gone" (404) from "the owner could not answer" (503) by
    this exception's type, and answering 503 for a message that no longer
    exists would park a case waiting for a row that is never coming back.
    """


class MessageHidden(ChatError):
    """The message is hidden by moderation: its author may not edit it."""


class NotModerator(ChatError):
    """The caller does not moderate this scope."""


class MoveRefused(ChatError):
    """A move the rules refuse: another scope, not a room, a system line,
    a tombstone, a hidden message, or a closed target."""


class NotEditable(ChatError):
    """A system line, or a message past its EDIT_WINDOW_S."""


class IncompleteSubject(ChatError):
    """Half a subject — a type without a key, or a key without a type."""


class TooManyParticipants(ChatError):
    """More people than one request may put into a group (400)."""

    def __init__(self, limit: int):
        super().__init__(f"at most {limit} participants per group request")
        self.limit = limit


class NotScopeMember(ChatError):
    """The caller may not read this room (403, the module's one membership
    key — the same answer a non-participant gets).

    ``restricted`` is True when the room carries an access policy
    (:mod:`stapel_chat.access`): there the door answers 404, because a reader
    the policy leaves out must not learn that the room exists.
    """

    def __init__(self, *args, restricted: bool = False):
        super().__init__(*args)
        self.restricted = restricted


class RoomClosed(ChatError):
    """The room is closed: read-only for everyone, managers included."""


class NotARoom(ChatError):
    """A room-only operation (rename, close, hide, pin) on an explicit thread."""


class WriteForbidden(ChatError):
    """The caller reads this room but may not post in it — the room's
    ``write_capability`` (:mod:`stapel_chat.access`) is not theirs."""


class SendRefused(ChatError):
    """This party may not do that here — the module's ONE refusal.

    Raised where a block stands between two people: at send since 0.6.0, and
    since 0.6.1 also when one of them tries to OPEN a new direct thread with
    the other. Deliberately the same exception and the same error key in both
    places. A second refusal vocabulary for the creation door would be a
    second thing to disclose: a client that could tell "refused to open" from
    "refused to send" could tell a block from a coincidence, which is exactly
    what the non-disclosure rule exists to prevent.

    It carries **no reason and no direction**, and it must never grow either:
    the whole point of a block is that the blocked party is not told about it,
    and an exception with a `reason` attribute is an exception whose reason
    ends up in a response body eventually. What the refused party sees is
    indistinguishable from any other closed door.
    """


class BoundaryRefused(SendRefused):
    """The workspace boundary stands in the way (:mod:`stapel_chat.boundary`):
    the two share no active workspace, or a group's participant (or its owner)
    no longer belongs. Its own error key, because it is a fact about
    workspaces and not about a person; it names nobody, and an id that does
    not exist raises it too."""


class KindDisabled(SendRefused):
    """The conversation's kind is not in ``CHAT_KINDS``: its history stays
    (``DISABLED_KINDS_READABLE``) and nobody writes into it."""


# ── Conversation creation ───────────────────────────────────────────────


def create_direct(
    *,
    owner,
    other_user_id,
    scope_key: str = "",
    subject_type: str = "",
    subject_key: str = "",
) -> Conversation:
    """Get-or-create the direct thread between ``owner`` and ``other_user_id``
    **about** ``(subject_type, subject_key)``.

    Idempotent by ``(scope_key, {owner, other}, subject)`` — a second call for
    the same pair and the same subject (in either order) returns the existing
    thread rather than a duplicate. The race between two concurrent
    first-creates is resolved by the partial unique constraint on
    ``direct_key``: the loser catches the IntegrityError and returns the
    winner's row.

    **The subject is part of the identity, and that is the change 0.6.0 is
    for.** Through 0.5.x the key was the pair alone, so two people had exactly
    one thread between them forever: a buyer asking about a second listing
    landed in the conversation about the first, under the first one's header.
    Every consumer that cared had to keep its own table mapping many subjects
    onto that one thread and pick which to render. Now the second listing is
    its own thread, and the pair-only thread is simply the one with no
    subject — which every conversation created before this release is.

    An unregistered ``subject_type`` is refused (:class:`UnknownSubjectType`):
    a subject nothing can render is the defect this surface exists to close,
    and storing one would push the failure to the moment somebody opens the
    thread.

    **A block refuses a NEW thread and never an existing one — 0.6.1.** The
    two halves of this verb are not the same act, and the distinction is the
    whole of the change:

    * Opening a thread that does not exist yet is a WRITE, and a blocked pair
      may not perform it. Through 0.6.0 they could: the block only reached the
      send path, so a blocked buyer opened the thread, typed, pressed Enter
      and discovered the wall there. Every consumer that wanted the door shut
      earlier had to keep its own pre-creation check — which is the door
      stapel-classified is deleting now that this exists.
    * Returning a thread that already exists is a READ of history, and **a
      block never deletes history** — the fleet's standing rule. Both parties
      keep seeing everything already said to each other; neither can add to
      it, because the send path (0.6.0) still refuses. Refusing here instead
      would take a conversation away from two people as a side effect of one
      of them tapping "block", and neither of them asked for that.

    So the provider is consulted **only on the create branch**, after the
    lookup has already failed to find a thread. A pair with an existing thread
    costs no block or workspace call at all — which also means an outage in the block store
    can never stand between somebody and their own correspondence.

    The create branch also asks ``DIRECT_MESSAGE_AUTHORIZER``
    (:mod:`stapel_chat.authorize`) and checks that the other user exists. All
    three refusals are the same :class:`SendRefused`; where the default rule
    is on, no shared workspace is :class:`BoundaryRefused`, for an id that
    does not exist as well.
    """
    subject_type = (subject_type or "").strip()
    subject_key = (subject_key or "").strip()
    if subject_type or subject_key:
        # Both or neither. Half a subject renders as badly as a wrong one.
        if not (subject_type and subject_key):
            raise IncompleteSubject(
                "a subject needs both subject_type and subject_key"
            )
        resolve_subject_type(subject_type)

    # One person is one key, however the caller spelled the id.
    other_pk = _user_pk(other_user_id)
    if other_pk == owner.pk:
        raise SendRefused()
    if other_pk is not None:
        other_user_id = other_pk
    key = _direct_key(scope_key, owner.pk, other_user_id, subject_type, subject_key)
    existing = Conversation.objects.filter(
        kind=ConversationKind.DIRECT, direct_key=key
    ).first()
    if existing is not None:
        # A read of history. No block call, and therefore no way for the block
        # store's availability to stand between two people and what they
        # already said. See the docstring: this branch is the point of 0.6.1
        # as much as the refusal below is.
        return existing
    _refuse_unreachable_target(
        owner,
        other_pk,
        DirectContext(
            action=ACTION_OPEN, scope_key=scope_key,
            subject_type=subject_type, subject_key=subject_key,
        ),
    )
    try:
        with mutate_and_emit() as emit:
            conv = Conversation.objects.create(
                kind=ConversationKind.DIRECT,
                scope_key=scope_key,
                direct_key=key,
                subject_type=subject_type,
                subject_key=subject_key,
            )
            ConversationParticipant.objects.bulk_create(
                [
                    ConversationParticipant(conversation=conv, user=owner),
                    ConversationParticipant(conversation=conv, user_id=other_user_id),
                ]
            )
            _emit_created(emit, conv, creator=owner)
        return conv
    except IntegrityError:
        # Lost the create race — return the winner's thread.
        winner = Conversation.objects.filter(
            kind=ConversationKind.DIRECT, direct_key=key
        ).first()
        if winner is not None:
            return winner
        raise


def create_group(
    *,
    owner,
    participant_ids=None,
    scope_key: str = "",
    subject_type: str = "",
    subject_key: str = "",
) -> Conversation:
    """Create a group thread with ``owner`` plus ``participant_ids`` (deduped).
    Group threads are never deduplicated — each call is a new conversation, so
    the subject here is a label rather than half of an identity.

    Putting somebody into a group reaches them as a direct thread does, so
    ``DIRECT_MESSAGE_AUTHORIZER`` is asked about each member. One refused, or
    one who does not exist, refuses the whole group with the same
    :class:`SendRefused` (:class:`BoundaryRefused` under the default rule), and
    nothing is created. ``owner`` is stored: with the workspace boundary on the
    group's participants belong through them (:mod:`stapel_chat.cutoff`). More people than
    ``MAX_GROUP_PARTICIPANTS`` is :class:`TooManyParticipants`, before any of
    them is looked up."""
    subject_type = (subject_type or "").strip()
    subject_key = (subject_key or "").strip()
    if subject_type or subject_key:
        if not (subject_type and subject_key):
            raise IncompleteSubject(
                "a subject needs both subject_type and subject_key"
            )
        resolve_subject_type(subject_type)
    members = _reachable_members(
        owner,
        participant_ids or [],
        DirectContext(
            action=ACTION_ADD, scope_key=scope_key,
            subject_type=subject_type, subject_key=subject_key,
        ),
    )
    with mutate_and_emit() as emit:
        conv = Conversation.objects.create(
            kind=ConversationKind.GROUP,
            scope_key=scope_key,
            subject_type=subject_type,
            subject_key=subject_key,
            owner=owner,
        )
        ConversationParticipant.objects.bulk_create(
            ConversationParticipant(conversation=conv, user_id=pk, via_workspace=via)
            for pk, via in {owner.pk: None, **members}.items()
        )
        _emit_created(emit, conv, creator=owner)
    return conv


def create_support(*, customer, scope_key: str = "") -> Conversation:
    """Open a support thread for ``customer`` (unassigned, status=open) — it
    lands in the operator queue until an operator is assigned."""
    with mutate_and_emit() as emit:
        conv = Conversation.objects.create(
            kind=ConversationKind.SUPPORT,
            scope_key=scope_key,
            support_status=SupportStatus.OPEN,
        )
        ConversationParticipant.objects.create(conversation=conv, user=customer)
        _emit_created(emit, conv, creator=customer)
    return conv


# ── Rooms (membership=scope) ───────────────────────────────────────────


def _checked_subject(subject_type: str, subject_key: str) -> tuple[str, str]:
    subject_type = (subject_type or "").strip()
    subject_key = (subject_key or "").strip()
    if subject_type or subject_key:
        if not (subject_type and subject_key):
            raise IncompleteSubject(
                "a subject needs both subject_type and subject_key"
            )
        resolve_subject_type(subject_type)
    return subject_type, subject_key


def create_room(
    *,
    scope_key: str,
    title: str = "",
    creator=None,
    subject_type: str = "",
    subject_key: str = "",
    description: str = "",
) -> Conversation:
    """Create a ROOM: a group thread every member of ``scope_key`` reads and
    writes (``membership=scope``).

    Authority to create one is the caller's business (the view asks
    ``ScopeProvider.can_manage_rooms``; a sibling service calling
    :func:`open_subject_room` has its own rule). Rooms with a subject are
    created through :func:`open_subject_room`, which is idempotent; this one
    always creates. The creator, when given, gets the first participant row.
    """
    subject_type, subject_key = _checked_subject(subject_type, subject_key)
    with mutate_and_emit() as emit:
        conv = Conversation.objects.create(
            kind=ConversationKind.GROUP,
            membership=Membership.SCOPE,
            scope_key=scope_key,
            title=(title or "").strip()[:200],
            description=(description or "").strip()[:ROOM_DESCRIPTION_MAX],
            subject_type=subject_type,
            subject_key=subject_key,
        )
        if creator is not None:
            ConversationParticipant.objects.create(conversation=conv, user=creator)
        _emit_created(emit, conv, creator=creator)
    return conv


#: Longest room description kept, in characters.
ROOM_DESCRIPTION_MAX = 2000

#: What :func:`update_room` may change.
ROOM_FIELDS = ("title", "description", "state", "hidden", "pinned")


def _room_card(conv: Conversation) -> dict:
    return {
        "title": conv.title,
        "description": conv.description,
        "state": conv.state,
        "hidden": conv.hidden_at is not None,
        "pinned": conv.pinned,
    }


def update_room(*, conversation: Conversation, actor, changes: dict) -> tuple:
    """Rename, describe, close/reopen, hide/unhide or pin a ROOM.

    Returns ``(room, changed)`` where ``changed`` is ``{field: [before,
    after]}`` — empty when nothing moved (an idempotent PATCH writes, emits
    and announces nothing). Authority is the caller's (the view asks
    ``ScopeProvider.can_update_rooms``).

    Written with ``update()``, not ``save()``: ``updated_at`` is the inbox's
    activity order, and renaming a topic is not activity in it. A state
    change posts a system line (``chat.room.closed:<actor>`` /
    ``chat.room.reopened:<actor>``) so the history says when; the rest is
    announced live (``chat.room.updated`` on the room's stream,
    ``chat.inbox.room_updated`` to its readers' inboxes) and durable on the
    conversation over REST. Emits ``chat.conversation.updated`` — the audit
    record, with before and after.
    """
    if not is_room(conversation):
        raise NotARoom()
    unknown = set(changes) - set(ROOM_FIELDS)
    if unknown:
        raise ValueError(f"not a room field: {sorted(unknown)}")
    with mutate_and_emit() as emit:
        conv = Conversation.objects.select_for_update().get(pk=conversation.pk)
        before = _room_card(conv)
        values: dict = {}
        if "title" in changes and changes["title"] is not None:
            values["title"] = str(changes["title"]).strip()[:200]
        if "description" in changes and changes["description"] is not None:
            values["description"] = str(changes["description"]).strip()[
                :ROOM_DESCRIPTION_MAX
            ]
        if "state" in changes and changes["state"] is not None:
            if changes["state"] not in RoomState.values:
                raise ValueError(f"state must be one of {RoomState.values}")
            values["state"] = changes["state"]
        if "pinned" in changes and changes["pinned"] is not None:
            values["pinned"] = bool(changes["pinned"])
        if "hidden" in changes and changes["hidden"] is not None:
            if bool(changes["hidden"]) != (conv.hidden_at is not None):
                values["hidden_at"] = timezone.now() if changes["hidden"] else None
        for name, value in values.items():
            setattr(conv, name, value)
        after = _room_card(conv)
        changed = {k: [before[k], after[k]] for k in ROOM_FIELDS if before[k] != after[k]}
        if not changed:
            return conv, {}
        Conversation.objects.filter(pk=conv.pk).update(**values)
        emit(
            "chat.conversation.updated",
            {
                "conversation_id": str(conv.id),
                "scope_key": conv.scope_key,
                "subject_type": conv.subject_type,
                "subject_key": conv.subject_key,
                "actor_id": str(actor.pk) if actor is not None else None,
                "changed": changed,
                "room": after,
                "updated_at": timezone.now().isoformat(),
            },
            key=str(conv.pk),
        )
        if "state" in changed:
            marker = (
                SYSTEM_MARKER_ROOM_CLOSED if conv.state == RoomState.CLOSED
                else SYSTEM_MARKER_ROOM_REOPENED
            )
            post_message(
                conversation=conv,
                sender=None,
                kind=MessageKind.SYSTEM,
                body=f"{marker}:{actor.pk}" if actor is not None else marker,
            )
        recipients = _fanout_recipients(conv, cutoff.EVERYBODY)
        names = sorted(changed)
        transaction.on_commit(
            lambda: realtime.broadcast_room_updated(
                conv, names, participant_ids=readable_recipients(conv, recipients)
            )
        )
    return conv, changed


def open_subject_room(
    *,
    scope_key: str,
    subject_type: str,
    subject_key: str,
    title: str = "",
    creator=None,
) -> tuple[Conversation, bool]:
    """Get-or-create THE room about ``(subject_type, subject_key)`` in
    ``scope_key``. Returns ``(room, created)``.

    One room per subject per scope (``room_key``, uniquely constrained among
    rooms), so a discussion under a post is found again by asking for it,
    and the subject's owner never has to store the room id. The create race
    is resolved by the constraint: the loser returns the winner's row.
    """
    subject_type, subject_key = _checked_subject(subject_type, subject_key)
    if not subject_type:
        raise IncompleteSubject("a subject room needs a subject")
    key = _room_key(scope_key, subject_type, subject_key)
    existing = Conversation.objects.filter(
        membership=Membership.SCOPE, room_key=key
    ).first()
    if existing is not None:
        return existing, False
    try:
        with mutate_and_emit() as emit:
            conv = Conversation.objects.create(
                kind=ConversationKind.GROUP,
                membership=Membership.SCOPE,
                scope_key=scope_key,
                room_key=key,
                title=(title or "").strip()[:200],
                subject_type=subject_type,
                subject_key=subject_key,
            )
            if creator is not None:
                ConversationParticipant.objects.create(
                    conversation=conv, user=creator
                )
            _emit_created(emit, conv, creator=creator)
        return conv, True
    except IntegrityError:
        winner = Conversation.objects.filter(
            membership=Membership.SCOPE, room_key=key
        ).first()
        if winner is not None:
            return winner, False
        raise


def refresh_room_access(*, scope_key: str, subject_type: str, subject_key: str) -> dict:
    """Re-ask a subject room's access policy now and end the live
    subscriptions of everybody it no longer admits.

    The host calls this (``chat.refresh_room_access``) when it changes who may
    read a subject — a visibility switch, an author removed, a capability
    taken away. Without the call the change still takes effect: every REST
    read asks the policy, and an open socket re-asks it every
    ``STAPEL_REALTIME['AUTHORIZE_CACHE_S']`` seconds. With it, the open
    socket closes now. Returns ``{"conversation_id", "revoked": [user ids]}``;
    ``conversation_id`` is ``None`` when no room exists for the subject yet.
    """
    key = _room_key(scope_key, subject_type, subject_key)
    conv = Conversation.objects.filter(membership=Membership.SCOPE, room_key=key).first()
    if conv is None:
        return {"conversation_id": None, "revoked": []}
    ids = _participant_ids(conv)
    allowed = set(readable_recipients(conv, ids))
    revoked = [uid for uid in ids if uid not in allowed]
    for uid in revoked:
        realtime.revoke_participant(conv.pk, uid, reason=realtime.KICK_ACCESS_REVOKED)
    return {"conversation_id": str(conv.pk), "revoked": revoked}


def room_states(conversations, *, viewer) -> dict:
    """``{conversation pk: (access_mode, can_post)}`` for the ROOMS among
    ``conversations``, as ``viewer`` sees them — one policy resolution per
    page. Explicit threads are absent (their answer is ``("", True)``)."""
    from .access import AccessChecker, resolve_access

    rooms = [c for c in conversations if is_room(c)]
    if not rooms:
        return {}
    resolved = resolve_access(rooms)
    checker = AccessChecker()
    out = {}
    for conv in rooms:
        access = resolved.get(conv.pk)
        out[conv.pk] = (
            access.mode if access is not None else "",
            bool(
                access is not None
                and conv.state != RoomState.CLOSED
                and checker.postable(viewer, conv, access)
            ),
        )
    return out


def is_room(conv: Conversation) -> bool:
    return conv.membership == Membership.SCOPE


def room_participant(conv: Conversation, user, checker=None) -> ConversationParticipant:
    """The caller's participant row in a ROOM, created on first contact.

    The scope provider and the room's access policy (:mod:`stapel_chat.access`)
    are asked EVERY time, before the row is read: the row holds markers (read,
    delivered, left, cleared), never the right to enter, so somebody removed
    from the scope — or left out by the subject's policy — is refused at once
    even though their row stays. Raises :class:`NotScopeMember`; a provider
    that cannot answer raises its own 503, an access policy that cannot be
    resolved raises :class:`~stapel_chat.access.AccessUnavailable` (503).
    """
    from .access import AccessChecker, access_of

    access = access_of(conv)
    checker = checker or AccessChecker()
    if not checker.can_read(user, conv, access):
        raise NotScopeMember(restricted=access.restricted)
    row, _ = ConversationParticipant.objects.get_or_create(
        conversation=conv, user=user
    )
    return row


def require_can_post(conv: Conversation, user, checker=None) -> None:
    """Refuse an authored write into a ROOM the caller may not post in.

    Raises :class:`NotScopeMember` when they may not even read it and
    :class:`WriteForbidden` when the room's ``write_capability`` is not
    theirs. A no-op for explicit threads, whose participant row is the right.
    """
    if not is_room(conv):
        return
    from .access import AccessChecker, access_of

    access = access_of(conv)
    checker = checker or AccessChecker()
    if not checker.can_read(user, conv, access):
        raise NotScopeMember(restricted=access.restricted)
    if conv.state == RoomState.CLOSED:
        raise RoomClosed()
    if not checker.can_write(user, conv, access):
        raise WriteForbidden()


def readable_recipients(conv: Conversation, user_ids, *, unasked: bool = False) -> list:
    """The subset of ``user_ids`` that may still read ``conv``.

    A direct thread or a group keeps those the host's scope still admits, and a
    direct thread's ``unasked`` line nobody whose two people share no workspace
    any more (:func:`gate.inbox_readers`). A ROOM keeps only current scope members its access policy
    admits: a participant row outlives the right that created it, and a
    fan-out to every row would put the room's messages into the inbox of
    somebody who has left the scope or lost the capability. Never raises: an
    unanswerable question sends to nobody's inbox, and the durable rows are
    still there for every reader who asks over REST.
    """
    ids = [str(u) for u in user_ids]
    if not ids:
        return ids
    from .access import AccessChecker, resolve_access

    try:
        if not is_room(conv):
            return gate.inbox_readers(conv, ids, unasked=unasked)
        access = resolve_access([conv]).get(conv.pk)
        allowed = AccessChecker().readers(conv, access, ids)
    except Exception:  # noqa: BLE001 — a fan-out never breaks a committed write
        logger.warning(
            "stapel_chat: could not resolve the readers of conversation %s; its inbox "
            "fan-out goes to nobody", conv.pk, exc_info=True,
        )
        return []
    return [uid for uid in ids if uid in allowed]


def _join_scope_rooms(qs, *, viewer, scope_key: str) -> None:
    """Give ``viewer`` a participant row in every room of ``scope_key`` among
    ``qs`` they have none in yet, so rooms show on their inbox (and get its
    fan-out) before they ever opened one. A no-op for a non-member.
    """
    from .scope import get_scope_provider

    from .access import AccessChecker, resolve_access

    rooms = qs.filter(membership=Membership.SCOPE, scope_key=scope_key).exclude(
        participants__user=viewer
    )
    ids = list(rooms.values_list("pk", flat=True)[:500])
    if not ids:
        return
    if not get_scope_provider().is_scope_member(viewer, scope_key):
        return
    # A room whose access policy leaves the viewer out is not joined: the row
    # would put it on their list and route its fan-out to their inbox.
    found = list(Conversation.objects.filter(pk__in=ids))
    resolved = resolve_access(found)
    checker = AccessChecker()
    ids = [c.pk for c in found if checker.listable(viewer, c, resolved.get(c.pk))]
    if not ids:
        return
    ConversationParticipant.objects.bulk_create(
        [ConversationParticipant(conversation_id=pk, user=viewer) for pk in ids],
        ignore_conflicts=True,
    )


def _exclude_foreign_rooms(qs, *, viewer):
    """Drop the rooms ``viewer`` may no longer read: every room of a scope
    they are no longer a member of, and every room whose access policy
    (:mod:`stapel_chat.access`) leaves them out or cannot be resolved right
    now. Their participant rows stay (history and markers), the rooms leave
    the list — and with it the unread badge, the search and the preview,
    which all read this same queryset."""
    from .access import (
        AccessChecker,
        resolve_access,
        restricted_subject_types,
        unregistered_rooms,
    )
    from .scope import get_scope_provider

    provider = get_scope_provider()
    scopes = set(
        qs.filter(membership=Membership.SCOPE).values_list("scope_key", flat=True)
    )
    gone = [key for key in scopes if not provider.is_scope_member(viewer, key)]
    if gone:
        qs = qs.exclude(membership=Membership.SCOPE, scope_key__in=gone)
    qs = qs.exclude(pk__in=unregistered_rooms(Conversation.objects.all()).values("pk"))
    restricted = restricted_subject_types()
    if not restricted:
        return qs
    candidates = list(
        Conversation.objects.filter(
            pk__in=qs.filter(
                membership=Membership.SCOPE, subject_type__in=restricted
            ).values("pk")
        )
    )
    if not candidates:
        return qs
    resolved = resolve_access(candidates)
    checker = AccessChecker(provider)
    hidden = [
        c.pk for c in candidates if not checker.listable(viewer, c, resolved.get(c.pk))
    ]
    return qs.exclude(pk__in=hidden) if hidden else qs


def _emit_created(emit, conv: Conversation, creator=None) -> None:
    """Write ``chat.conversation.created`` into the outbox, in the same
    transaction as the row.

    Before this existed nothing downstream could react to a new thread: a
    consumer learned a conversation existed only when the first message
    arrived on ``chat.message``, so every binding of a thread to a domain
    object had to be driven from the client that created it — which is a
    client telling the server what happened, in a fleet that is otherwise
    server-authoritative about exactly this.

    Emitted **only on a real create**. ``create_direct`` returning an existing
    thread is not a creation, and a consumer that received one per idempotent
    retry would be right to double-bind.
    """
    emit(
        "chat.conversation.created",
        {
            "conversation_id": str(conv.id),
            "kind": conv.kind,
            "scope_key": conv.scope_key,
            "subject_type": conv.subject_type,
            "subject_key": conv.subject_key,
            "creator_id": str(creator.pk) if creator is not None else None,
            "participant_ids": _participant_ids(conv),
            "created_at": conv.created_at.isoformat(),
        },
        key=str(conv.pk),
    )


def _reachable_members(owner, participant_ids, context: DirectContext) -> dict:
    """The pks of ``participant_ids`` without ``owner`` and repeats, each with
    the workspace shared with ``owner`` (``None`` where nobody asked), or
    :class:`SendRefused` when one is unknown or refused by the authorizer.

    Everybody is looked up and asked about before anybody is refused, as in
    :func:`_refuse_unreachable_target`.
    """
    from django.contrib.auth import get_user_model

    # Keyed by the pk, or by the raw text of what is not one.
    named = {}
    for uid in participant_ids:
        pk = _user_pk(uid)
        named.setdefault(str(uid) if pk is None else pk, pk)
    named.pop(owner.pk, None)
    limit = max_group_participants()
    if len(named) > limit:
        raise TooManyParticipants(limit)
    pks = list(named.values())
    if None in pks:
        raise SendRefused()
    if not pks:
        return {}
    known = get_user_model().objects.filter(pk__in=pks).count()
    places = _refuse_unauthorized(
        owner, pks, context, boundary.GROUP_CREATE, known == len(pks)
    )
    return {pk: places.get(str(pk)) for pk in pks}


def _refuse_unauthorized(
    initiator, target_pks, context: DirectContext, door: str, others_admit: bool = True
) -> dict:
    """Raise unless the authorizer lets ``initiator`` reach every target and
    ``others_admit`` (what the caller already found: existence, blocks).

    The shipped rule is asked once for everybody and answers before
    ``others_admit`` does, so an id that names nobody reads as somebody of
    another workspace. A host's own authorizer is asked per person; it replaces
    the rule in direct threads and adds to it for a group, whose participants
    the boundary goes on deciding about.

    Returns the workspace shared with each target, where the rule was asked.
    """
    shipped, places = boundary.rule_applies(), {}
    if shipped or (door == boundary.GROUP_CREATE and boundary.boundary_on()):
        found = boundary.shared(door, initiator.pk, target_pks)
        if found.outside:
            raise BoundaryRefused()
        places = found.inside
    if not shipped and not all([may_reach(initiator, pk, context) for pk in target_pks]):
        raise SendRefused()
    if not others_admit:
        raise SendRefused()
    return places


# ── Sending ─────────────────────────────────────────────────────────────


@cutoff.asks_again
def post_message(
    *,
    conversation: Conversation,
    sender=None,
    body: str = "",
    attachments=None,
    reply_to=None,
    kind: str = MessageKind.TEXT,
    client_msg_id: str = "",
    mention_ids=(),
) -> Message:
    """Append a message to ``conversation`` and emit ``chat.message``.

    ``mention_ids`` names the users this message mentions; with
    ``NOTIFICATION_TYPES["mention"]`` set, those who read the conversation
    are notified after commit (and the replied-to author with ``reply``) —
    :mod:`stapel_chat.notify`. An idempotent retry notifies nobody again.
    The Action carries them, the replied-to author and whom chat may push
    (``push_candidate_ids``).

    Allocates the next ``seq`` under a row lock, persists the row and writes the
    outbox event in one transaction; schedules best-effort realtime fan-out
    ``on_commit``. Retries on a seq collision (see ``_MAX_SEQ_RETRIES``).

    ``sender=None`` + ``kind=system`` is the system-line form (assignment,
    resolve, …). ``reply_to`` must belong to the same conversation.

    ``client_msg_id`` makes the send **idempotent**: a client that pressed
    Enter, lost the socket before the frame came back and retried gets the
    same message, not a second one. Passing the same id twice returns the
    first row untouched (no new seq, no second emit).

    Attachments arrive as descriptors and are normalized + enriched from the
    CDN here, once, so every later reader — REST, replay, the Action — sees
    the same metadata and no consumer has to resolve a ref again.
    """
    if reply_to is not None and reply_to.conversation_id != conversation.pk:
        raise InvalidReply("reply_to is not a message of this conversation")
    if sender is not None:
        # Every authored write, whichever door it came through (REST, the
        # socket, a sibling service): the room's access policy decides.
        require_can_post(conversation, sender)
    readers = _refuse_write(conversation, sender)
    client_msg_id = (client_msg_id or "").strip()[:64]
    if client_msg_id:
        existing = _idempotent_twin(conversation, sender, kind, client_msg_id)
        if existing is not None:
            return existing
    attachments = prepare_attachments(
        attachments, sender=sender, conversation=conversation
    )
    reply_to_id = reply_to.pk if reply_to is not None else None
    # Read twice (the event, the pushes): a one-shot iterable must survive.
    try:
        mention_ids = tuple(mention_ids or ())
    except Exception:  # noqa: BLE001 — never worth the send; the pushes log it
        pass
    last_err: IntegrityError | None = None
    for _ in range(_MAX_SEQ_RETRIES):
        try:
            msg = _post_once(
                conversation, sender, body, attachments, reply_to_id, kind,
                client_msg_id, readers, mention_ids,
            )
            from .notify import schedule_message_notifications

            schedule_message_notifications(msg, conversation, mention_ids)
            return msg
        except IntegrityError as exc:
            last_err = exc
            if client_msg_id:
                # The collision may be the idempotency constraint rather than
                # the seq one — a concurrent retry of the same send.
                twin = _idempotent_twin(conversation, sender, kind, client_msg_id)
                if twin is not None:
                    return twin
            continue
    raise last_err  # pragma: no cover - exhausted retries


def _idempotent_twin(conversation, sender, kind, client_msg_id):
    """The message an earlier send with this key produced, or None.

    Scoped exactly as the unique constraints are: per (conversation, sender)
    for authored messages, per conversation for system lines. Matching on the
    conversation alone returned another participant's message as the result
    of this one's send.
    """
    rows = Message.objects.filter(
        conversation_id=conversation.pk, client_msg_id=client_msg_id
    )
    if kind == MessageKind.SYSTEM:
        return rows.filter(kind=MessageKind.SYSTEM).first()
    if sender is None:
        return None
    return rows.exclude(kind=MessageKind.SYSTEM).filter(sender_id=sender.pk).first()


def post_system_message(
    conversation_id, body: str, client_msg_id: str = ""
) -> Message:
    """Append one SYSTEM line to a conversation, on behalf of no user.

    The service half of the ``chat.post_system_message`` Function, and
    deliberately not a thin alias for :func:`post_message`: it hard-codes
    ``sender=None`` and ``kind=system``, so neither the bus nor a host
    misconfiguration can turn it into a way of saying something *as a person*.
    In a product where the thread is the record of a deal, a bus-reachable
    "post as this user" is not a convenience, it is a forgery tool.

    Raises :class:`ConversationNotFound` for an unknown or malformed id — the
    caller is holding that id for a reason and must be told it is dead.

    Block rules do not apply: there is no sender for two people to have
    blocked, and a system line is a statement of what happened, not somebody
    reaching somebody. Two people who blocked each other still get the line
    saying their call was declined.
    """
    body = (body or "").strip()
    if not body:
        # The schema already refuses it; this is the second wall, because a
        # blank system line is a message that renders as nothing and cannot
        # be edited or deleted (`edit_message` refuses non-text kinds).
        raise ValueError("a system line needs a body")
    try:
        conv = Conversation.objects.filter(pk=conversation_id).first()
    except (ValidationError, ValueError, TypeError) as exc:
        raise ConversationNotFound(str(conversation_id)) from exc
    if conv is None:
        raise ConversationNotFound(str(conversation_id))
    return post_message(
        conversation=conv,
        sender=None,
        body=body,
        kind=MessageKind.SYSTEM,
        client_msg_id=client_msg_id or "",
    )


def _user_pk(value):
    """``value`` as a user pk, or ``None`` when it cannot be one."""
    from django.contrib.auth import get_user_model

    try:
        return get_user_model()._meta.pk.to_python(value)
    except (ValidationError, ValueError, TypeError):
        return None


def _refuse_unreachable_target(owner, target_pk, context: DirectContext) -> None:
    """Refuse to OPEN a direct thread with somebody who does not exist, whom a
    block separates from ``owner``, or whom the authorizer does not allow.

    Every question is asked before any is answered, so neither the refusal nor
    its cost says which one it was. An id that is not even well-formed skips
    the questions: its shape is no secret to the caller who wrote it.

    The creation half of the same rule ``_refuse_direct_write`` states for the
    send path, and it obeys the same three: the refusal is
    :class:`SendRefused` — the very same exception and error key a refused
    send raises, so the two doors are not distinguishable from outside — it
    carries no direction, and :class:`BlockCheckUnavailable` travels untouched
    so a failing provider answers 503 rather than opening the thread.

    Only ever called where a thread is about to be **created**. Returning one
    that already exists does not come through here, deliberately.
    """
    from django.contrib.auth import get_user_model

    if target_pk is None:
        raise SendRefused()
    exists = get_user_model().objects.filter(pk=target_pk).exists()
    pair = (str(owner.pk), str(target_pk))
    blocked = frozenset(pair) in blocked_pairs([pair])
    _refuse_unauthorized(
        owner, [target_pk], context, boundary.DIRECT_OPEN, exists and not blocked
    )


def _refuse_write(conv: Conversation, author) -> cutoff.Readers:
    """Who ``conv`` reaches now, or a refusal of ``author``'s write into it.

    Every authored write goes through here (send, edit, delete, a moderator's
    hide); ``author=None`` is a line on behalf of nobody, never refused. The
    answer is what :func:`_allocate_seq` and the fan-out need.
    """
    _refuse_disabled_kind(conv, author)
    _refuse_direct_write(conv, author)
    readers = cutoff.ask(conv, author)
    cutoff.refuse_writer(conv, readers, author)
    return readers


def _refuse_disabled_kind(conv: Conversation, author) -> None:
    if author is not None and not gate.kind_enabled(conv):
        raise KindDisabled()


def _refuse_direct_write(conv: Conversation, sender) -> None:
    """Refuse a send or an edit that a block, or the deployment's
    ``DIRECT_MESSAGE_AUTHORIZER``, stands in the way of.

    Enforced here, in the service, rather than in a view — because the socket
    is the canonical send path since 0.3.0 and a check that lived only in REST
    would be a block that stops nothing anybody actually does.

    **Direct threads only, and never support.** A block is a fact between two
    people; a group room is somebody else's convening and dropping one
    member's messages out of it silently is a different product. A support
    thread is never checked: an operator is not a peer, and a customer who
    blocked an agent would otherwise have muted the help desk.

    Raises :class:`SendRefused` (403, disclosing nothing) when blocked, and
    lets :class:`~stapel_chat.blocks.BlockCheckUnavailable` (503) travel
    untouched when the provider is present and failing. Those two must never
    collapse into one another: a 403 for an outage tells a sender they are
    blocked when they are not, and a delivered message for an outage is the
    provider failing OPEN.
    """
    if sender is None or conv.kind != ConversationKind.DIRECT:
        return
    others = [
        str(uid)
        for uid in ConversationParticipant.objects.filter(conversation=conv)
        .exclude(user_id=sender.pk)
        .values_list("user_id", flat=True)
    ]
    if not others:
        return
    pairs = [(str(sender.pk), other) for other in others]
    hits = blocked_pairs(pairs)
    for a, b in pairs:
        if frozenset((a, b)) in hits:
            raise SendRefused()
    context = DirectContext(
        action=ACTION_SEND, scope_key=conv.scope_key,
        conversation_id=str(conv.pk),
        subject_type=conv.subject_type, subject_key=conv.subject_key,
    )
    _refuse_unauthorized(sender, others, context, boundary.DIRECT_WRITE)


def _separated(user_id, others, *, across: bool = False) -> set:
    """Those of ``others`` no ephemeral signal passes to or from: a block or
    the workspace boundary stands between them and ``user_id`` (``across``: the
    boundary is asked about by the caller). When either
    cannot be asked, everybody counts. Nothing is owed for a withheld typing
    or presence signal, so there is no 503 to raise."""
    others = {str(uid) for uid in others}
    try:
        hits = blocked_pairs([(str(user_id), other) for other in others])
        out = {other for other in others if frozenset((str(user_id), other)) in hits}
        if boundary.rule_applies() and not across:
            out |= boundary.outside(boundary.DIRECT_WRITE, user_id, others - out)
        return out
    except BlockCheckUnavailable:
        return others


def _direct_counterparts(conversation_ids, user_id) -> dict:
    """``{conversation id: the other user's id}`` for the direct threads among
    ``conversation_ids``."""
    rows = (
        ConversationParticipant.objects.filter(
            conversation_id__in=list(conversation_ids),
            conversation__kind=ConversationKind.DIRECT,
        )
        .exclude(user_id=user_id)
        .values_list("conversation_id", "user_id")
    )
    return {cid: str(uid) for cid, uid in rows}


def _separated_direct_threads(conversation_ids, user_id, *, across: bool = False) -> set:
    """The direct threads among ``conversation_ids`` whose two people are
    :func:`_separated`, in one question per provider."""
    others = _direct_counterparts(conversation_ids, user_id)
    apart = _separated(user_id, others.values(), across=across)
    return {cid for cid, other in others.items() if other in apart}


def _may_signal(conversation: Conversation, user) -> bool:
    """Whether ``user``'s typing or receipt goes out to the conversation."""
    if not gate.kind_enabled(conversation):
        return False
    if conversation.kind == ConversationKind.DIRECT:
        return not _separated_direct_threads([conversation.pk], user.pk)
    return cutoff.may_signal(conversation, user)


def _participant_ids(conv: Conversation) -> list:
    return [
        str(uid)
        for uid in ConversationParticipant.objects.filter(
            conversation=conv
        ).values_list("user_id", flat=True)
    ]


def _fanout_recipients(conv: Conversation, readers: cutoff.Readers) -> list:
    """Whose INBOX stream a frame from this thread goes to.

    Everyone in the thread except those who have left it — a left thread is
    off that person's list, and pushing a row into an inbox that does not
    show it is how a badge appears over nothing. Callers who have just
    written an authored message never lose anybody this way:
    :func:`_resurface_participants` has already cleared the markers by the
    time this reads them. Nobody outside ``readers`` is on it, nor anybody a
    newer answer has cut since.
    """
    rows = ConversationParticipant.objects.filter(conversation=conv, left_at__isnull=True)
    if readers.governed:
        rows = rows.filter(cut_seq__isnull=True).exclude(user_id__in=readers.outside)
    return [str(uid) for uid in rows.values_list("user_id", flat=True)]


def _lock_conversation(conversation_pk) -> Conversation:
    """Lock and re-read one conversation row (inside the caller's atomic).

    The lock order of every write in this module is conversation(s) first —
    by pk when there are two — then the message row. One order is what keeps
    a hide racing an edit, or two opposite moves, from deadlocking.
    """
    return Conversation.objects.select_for_update().get(pk=conversation_pk)


def _lock_message(message_pk) -> Message:
    """Re-read a message under its row lock; call after its conversation's."""
    return Message.objects.select_for_update().get(pk=message_pk)


def _refuse_if_closed(conv: Conversation) -> None:
    if is_room(conv) and conv.state == RoomState.CLOSED:
        raise RoomClosed()


def _allocate_seq(
    conversation_pk, readers: cutoff.Readers
) -> tuple[Conversation, int]:
    """Lock the conversation row and take the next journal sequence.

    One counter serves both roles: a message's position in the thread when it
    is created, and its position in the revision journal every time it
    changes. That is what keeps ``rev_seq`` monotonic across creates, edits
    and deletes without a second counter to keep in step.

    ``readers`` is who the conversation reaches (:func:`cutoff.ask`, asked
    before the transaction). Whoever it leaves out is cut off here, one
    position before the row about to be written. An answer about somebody who
    owns the group no more ends the transaction, and whoever called asks again
    (:func:`cutoff.asks_again`).
    """
    conv = _lock_conversation(conversation_pk)
    cutoff.store(conv, readers, conv.last_seq)
    seq = conv.last_seq + 1
    conv.last_seq = seq
    conv.save(update_fields=["last_seq", "updated_at"])
    return conv, seq


def _post_once(
    conversation, sender, body, attachments, reply_to_id, kind, client_msg_id,
    readers, mention_ids,
) -> Message:
    from .notify import event_fields

    with mutate_and_emit() as emit:
        # Lock the conversation row so concurrent senders serialize on seq
        # allocation (the unique constraint + retry is the backstop for
        # backends that don't honor the lock).
        conv, seq = _allocate_seq(conversation.pk, readers)
        # Decided on the locked row, not the caller's instance: a close that
        # committed first is final, so no authored line follows its marker.
        if sender is not None:
            _refuse_if_closed(conv)
        msg = Message.objects.create(
            conversation=conv,
            sender=sender,
            seq=seq,
            rev_seq=seq,
            kind=kind,
            body=body,
            reply_to_id=reply_to_id,
            attachments=attachments,
            client_msg_id=client_msg_id,
        )
        # Before the fan-out reads its recipients: somebody wrote here, so the
        # thread is live again for everyone in it (see `leave_conversation`).
        _resurface_participants(conv, sender, readers)
        payload = _message_payload(msg, conv)
        payload.update(event_fields(msg, conv, mention_ids))
        emit("chat.message", payload, key=str(conv.pk))
        _schedule_fanout(msg, conv, readers)
    return msg


def _resurface_participants(
    conv: Conversation, sender, readers: cutoff.Readers = cutoff.EVERYBODY
) -> None:
    """An authored message un-hides the thread for everyone who had left it.

    The other half of :func:`leave_conversation`, and the reason leaving is
    allowed to be as cheap as it is: nobody can be talked to in a thread they
    cannot see, so a new line brings it back rather than being delivered into
    a room the recipient closed.

    **A SYSTEM line never resurfaces anybody** (``sender is None`` returns
    here), and that is not an optimization: the line that says somebody left
    is itself a system line, and a rule without this clause would put the
    thread straight back in the leaver's inbox with their own goodbye on it.
    Neither does a line somebody is not reached by (``readers``).
    """
    if sender is None:
        return
    ConversationParticipant.objects.filter(
        conversation=conv, left_at__isnull=False
    ).exclude(user_id__in=readers.outside).update(left_at=None)


def _delivers(conv: Conversation, msg: Message) -> bool:
    """A thread of a disabled kind sends no frame but the one that takes a
    message away, and a room whose subject type is not registered sends none. A
    line stored there on nobody's behalf waits in its history."""
    from .access import is_unregistered

    if is_unregistered(conv):
        return False
    return gate.kind_enabled(conv) or bool(msg.deleted_at or msg.hidden_at)


def _schedule_fanout(msg: Message, conv: Conversation, readers: cutoff.Readers) -> None:
    """After commit, push the frame to the conversation journal and every
    participant's inbox. Best-effort: a missed frame is recovered by replaying
    ``rev_seq``. Not an emit (no outbox), so it must run post-commit against
    the durable row. The stream has one frame for all its subscribers, so
    whoever is outside is disconnected first; while nobody can say who that is,
    no frame goes out and the next one makes every client fetch the gap."""
    recipients = _fanout_recipients(conv, readers)

    def _go():
        if not readers.live or not _delivers(conv, msg):
            return
        cutoff.close_sockets(conv.pk, readers)
        # A tombstone holds nothing to withhold.
        unasked = msg.sender_id is None and not (msg.deleted_at or msg.hidden_at)
        # A line of the library's own does not show a conversation; anything
        # else does, so only here is there a question to ask.
        inbox = not is_library_line(msg) or is_listed(conv.pk)
        realtime.broadcast_message(
            msg, conv,
            participant_ids=(
                readable_recipients(conv, recipients, unasked=unasked) if inbox else ()
            ),
        )
        cutoff.remember(conv.pk, readers)

    transaction.on_commit(_go)


def _message_payload(msg: Message, conv: Conversation) -> dict:
    """The ``chat.message`` / ``chat.message.edited`` Action payload: ids,
    positions, times and whether there are attachments. An event outlives the
    message in the outbox, the broker and every subscriber's store, so what was
    said is read by id (:func:`message_for_user`).

    ``EVENTS_CARRY_CONTENT`` adds the socket's whole message shape back."""
    attachments = msg.attachments or []
    payload = _event_content(msg, conv) if _events_carry_content() else {}
    payload.update(
        message_id=str(msg.id),
        conversation_id=str(conv.id),
        conversation_kind=conv.kind,
        scope_key=conv.scope_key,
        sender_id=str(msg.sender_id) if msg.sender_id else None,
        seq=msg.seq,
        rev_seq=msg.rev_seq,
        kind=msg.kind,
        reply_to=str(msg.reply_to_id) if msg.reply_to_id else None,
        has_attachments=bool(attachments),
        attachment_count=len(attachments),
        edited=msg.edited_at is not None,
        edited_at=_iso(msg.edited_at),
        deleted=msg.deleted_at is not None,
        deleted_at=_iso(msg.deleted_at),
        hidden=msg.hidden_at is not None,
        hidden_at=_iso(msg.hidden_at),
        moved_from=str(msg.moved_from_id) if msg.moved_from_id else None,
        moved_to=str(msg.moved_to_id) if msg.moved_to_id else None,
        created_at=msg.created_at.isoformat(),
    )
    return payload


def _iso(value):
    return value.isoformat() if value is not None else None


def _events_carry_content() -> bool:
    """``EVENTS_CARRY_CONTENT``: message text and attachments in the Actions."""
    from .conf import chat_settings

    return bool(chat_settings.EVENTS_CARRY_CONTENT)


def _event_content(msg: Message, conv: Conversation, **bounds) -> dict:
    """The socket's message shape plus the thread's kind and scope."""
    payload = realtime.message_payload(msg, conv, **bounds)
    payload["conversation_kind"] = conv.kind
    payload["scope_key"] = conv.scope_key
    return payload


def _emit_message_deleted(emit, message: Message, conv: Conversation, deleted_at) -> None:
    """Write ``chat.message.deleted``: the id every downstream copy is dropped
    by. Called inside the transaction that takes the content away."""
    emit(  # emit-check: ok — `emit` is the caller's mutate_and_emit() handle
        "chat.message.deleted",
        {
            "message_id": str(message.id),
            "conversation_id": str(conv.id),
            "conversation_kind": conv.kind,
            "scope_key": conv.scope_key,
            "sender_id": str(message.sender_id) if message.sender_id else None,
            "seq": message.seq,
            "rev_seq": message.rev_seq,
            "deleted_at": deleted_at.isoformat(),
        },
        key=str(conv.pk),
    )


# ── Leaving a conversation ──────────────────────────────────────────────

def leave_conversation(*, conversation: Conversation, user) -> bool:
    """``user`` leaves ``conversation``. Returns True if anything changed.

    **Leaving hides; it does not remove.** The participant row is stamped
    ``left_at`` and stays: the thread drops off this person's inbox and out of
    their unread counts (:func:`inbox_of`), their open subscription to it is
    revoked, and everyone else keeps the conversation exactly as it was —
    every message, every marker, the counterpart still listed. Nothing is
    deleted for anybody. That is the whole verb, and it is deliberately not
    "delete the conversation": in a marketplace thread the messages are the
    record of a deal between two people, and one of them tidying their inbox
    is not consent from the other to destroy it. **A staff hard delete is not
    here at all** — erasure has one path in this fleet, ``user.deleted`` into
    :class:`~stapel_chat.gdpr.ChatGDPRProvider`, and a second door onto the
    same data is a second door to get wrong.

    **A new message from the other side brings it back.** The marker is
    cleared for everyone in the thread by any *authored* message
    (:func:`_resurface_participants`), which is the honest rule for a 1:1: the
    alternative is a counterpart typing into a room that silently no longer
    reaches anybody, and this module refuses to deliver into a thread nobody
    can see. A system line clears nothing — including the one this function
    posts.

    Idempotent: leaving a thread already left changes nothing, posts no second
    line and returns False.

    A ``system`` line — ``chat.participant.left:<user_id>``, see
    :data:`SYSTEM_MARKER_LEFT` — records the departure in the thread itself,
    so the other participant is told by the transcript rather than by a
    counterpart who quietly stops answering. It raises no unread badge
    (system lines never do) and it resurfaces nobody.
    """
    with transaction.atomic():
        marked = ConversationParticipant.objects.filter(
            conversation=conversation, user=user, left_at__isnull=True
        ).update(left_at=timezone.now())
        if not marked:
            return False
        post_message(
            conversation=conversation,
            sender=None,
            kind=MessageKind.SYSTEM,
            body=f"{SYSTEM_MARKER_LEFT}:{user.pk}",
        )
        # After commit, and only then: the row that authorized the open
        # subscription has to be written before the socket is told about it.
        transaction.on_commit(
            lambda: realtime.revoke_participant(conversation.pk, user.pk)
        )
    return True


class OwnershipRefused(ChatError):
    """The group cannot be handed to that person; the text says why. Raised to
    an operator's tool, never to a client."""


def _group_row(conv: Conversation, user_id) -> ConversationParticipant:
    """``user_id``'s row in the locked group ``conv``, or :class:`OwnershipRefused`."""
    if conv.kind != ConversationKind.GROUP or is_room(conv):
        raise OwnershipRefused("only a group with its own participants has an owner")
    pk = _user_pk(user_id)
    row = pk is not None and ConversationParticipant.objects.filter(
        conversation=conv, user_id=pk
    ).first()
    if not row:
        raise OwnershipRefused("that person is not a participant of this group")
    return row


def transfer_group_ownership(
    *, conversation: Conversation, new_owner_id, readmit: bool = False,
    actor: str = "services",
) -> bool:
    """Make ``new_owner_id`` the owner of a group. True if anything changed.

    With the workspace boundary on, a group reaches the people who share a
    workspace with its owner, so this decides who writes and who is cut off from
    the next message on. The new owner must be a participant (one who only hid
    the thread is). A provisional mark, set while nobody could say, is lifted. A
    confirmed one refuses, unless ``readmit`` (:func:`readmit_participant`).
    Otherwise :class:`OwnershipRefused`. Naming the owner the library derived
    confirms the choice. Nobody is asked whether they share a workspace: that is
    the caller's to know. Everybody else's confirmed mark stays. Also works
    while the boundary is off, to prepare for it.
    """
    with transaction.atomic():
        conv = _lock_conversation(conversation.pk)
        row = _group_row(conv, new_owner_id)
        pk, marked = row.user_id, row.cut_seq is not None
        if marked and not row.cut_provisional:
            if not readmit:
                raise OwnershipRefused("the new owner is cut off from this group")
            readmit_participant(conversation=conv, user_id=pk, actor=actor)
        if conv.owner_id == pk and not conv.owner_derived and not marked:
            return False
        cutoff.seat_owner(conv.pk, pk, was=conv.owner_id, derived=False)
    logger.info(
        "chat group %s: owner is now %s (was %s)%s", conv.pk, pk, conv.owner_id,
        ", their provisional cut-off is lifted" if marked and row.cut_provisional else "",
    )
    return True


def readmit_participant(
    *, conversation: Conversation, user_id, actor: str = "services"
) -> bool:
    """Lift ``user_id``'s mark in a group, a confirmed one included, and log who
    did. They read everything withheld from them. True if there was a mark.

    The only way back for somebody who was cut off under an earlier owner. The
    rule itself goes on: the group's next message cuts them again unless they
    share a workspace with its owner.
    """
    with transaction.atomic():
        conv = _lock_conversation(conversation.pk)
        row = _group_row(conv, user_id)
        if row.cut_seq is None:
            return False
        ConversationParticipant.objects.filter(pk=row.pk).update(
            cut_seq=None, cut_provisional=None
        )
        transaction.on_commit(lambda: cutoff.forget(conv.pk))
        # On commit: a dry run readmits nobody.
        transaction.on_commit(lambda: logger.info(
            "chat group %s: %s readmitted participant %s, cut off at %s",
            conv.pk, actor, row.user_id, row.cut_seq,
        ))
    return True


def rejoin_conversation(*, conversation: Conversation, user) -> bool:
    """``user`` takes back their departure. Returns True if anything changed.

    The way back from :func:`leave_conversation`, and deliberately nothing
    more than that: the ``left_at`` stamp is cleared and the thread is on this
    person's list again, in the place the departure left it and with the badge
    it always had. **The read markers are never read or written here**, because
    leaving was not reading and coming back is not reading either, and
    ``updated_at`` is not touched either: coming back is not activity in the
    thread, so restoring five threads must not shuffle an inbox five times.
    Everyone else's view of the thread does not move, for the same reason it
    did not move when they left.

    Idempotent: rejoining a thread the caller is already in changes nothing
    and returns False. Membership is not created — a caller with no
    participant row is not a party, and this function is not a way to join a
    conversation nobody invited you to (the view answers such a caller 403
    before reaching here).

    **No system line is posted**, and that asymmetry with the departure is the
    point. A departure is announced because the counterpart is otherwise left
    facing silence they cannot explain; a return is the leaver undoing their
    own mistake, and the state a client renders from — ``left_at`` on the
    participant row — is cleared by this call. The module already clears the
    same marker silently on any authored message
    (:func:`_resurface_participants`); a line here and none there would
    announce one half of one transition and make a client's rendering depend
    on which path the thread came back by.
    """
    return bool(
        ConversationParticipant.objects.filter(
            conversation=conversation, user=user, left_at__isnull=False
        ).update(left_at=None)
    )


def inbox_of(qs, *, viewer):
    """The conversations that belong on ``viewer``'s list.

    A party to the thread who has **not left it**, of the conversations that
    are shown at all (:func:`stapel_chat.listing.listed`) — one rule, in one place,
    because the list, the unread badge and the ``unread=true`` chip all read
    it and a thread that left one of the three would show a badge nobody can
    open. Both conditions land in a single ``filter()`` on purpose: split
    across two calls the ORM joins the participant table twice and matches
    "somebody is you" against "somebody has not left", which is every thread
    with two people in it.
    """
    return listed(qs).filter(
        participants__user=viewer, participants__left_at__isnull=True
    ).distinct()


def left_of(qs, *, viewer):
    """The conversations ``viewer`` LEFT — the exact complement of
    :func:`inbox_of`, annotated with ``viewer_left_at``. A conversation that is
    not shown (:func:`stapel_chat.listing.listed`) is on neither.

    The two rules are written as one another's negation on purpose: every
    shown thread this person is a party to is on exactly one of the two lists, so a
    thread can never fall between them and become unreachable. That is the
    whole reason this exists — leaving hides a thread and destroys nothing,
    and a hidden thread with no listing that shows it is reachable only by a
    URL somebody kept.

    The single ``filter()`` matters here for the same reason it matters in
    :func:`inbox_of`: split in two it would match "somebody is you" against
    "somebody else has left", which is every thread anybody ever walked out
    of.

    ``viewer_left_at`` is a subquery, not the joined column: this list is
    ORDERED by it (most recently left first), and ordering on a multi-valued
    join orders by whichever participant row the join produced — the
    counterpart's departure, on a thread both of them left.
    """
    filtered = listed(qs).filter(
        participants__user=viewer, participants__left_at__isnull=False
    ).distinct()
    return filtered.annotate(
        viewer_left_at=Subquery(
            ConversationParticipant.objects.filter(
                conversation=OuterRef("pk"), user=viewer
            ).values("left_at")[:1],
            output_field=DateTimeField(),
        )
    )


# ── Clearing history, for one reader ────────────────────────────────────


def _history_floor():
    """The instant a participant who has NEVER cleared is treated as at.

    A value rather than ``NULL``, because ``created_at > NULL`` is ``NULL`` in
    SQL — which reads as false and would hide every message from everybody who
    never cleared anything. Coalescing to this instant is what lets one
    expression mean "sees everything" for a null mark and "sees what came
    after it" for a real one.

    It follows ``USE_TZ`` so it can be compared with ``created_at`` on a host
    that turned time zones off; no message predates it on either setting.
    """
    from django.conf import settings

    floor = datetime.datetime(1970, 1, 1)
    return floor.replace(tzinfo=datetime.timezone.utc) if settings.USE_TZ else floor


def clear_conversation(*, conversation: Conversation, user):
    """``user`` clears THEIR OWN history of ``conversation``. Returns the new
    mark, or ``None`` if the caller is not a participant.

    **It hides, for one person, and deletes nothing.** The participant row is
    stamped ``cleared_at`` and not one message row is read or written: the
    thread's messages are all still there, the counterpart's view of it does
    not change by a single pixel, and the deployment's record of the deal is
    intact. What changes is what THIS reader is served — every message created
    at or before the mark stops being listed
    (:func:`visible_messages`), counted (:func:`unread_count`,
    :func:`_unread_rows`), previewed (:func:`with_last_message`) and found by
    ``?search=`` (:func:`_last_line_q`, which reads those same preview
    columns, so the two cannot disagree).

    This is deliberately the only shape this affordance takes. A participant
    may erase a message they wrote (``error.403.chat_not_author`` guards the
    rest) and nobody — not the counterpart, not an operator — may erase
    somebody else's words or the thread's system lines; a "clear history" that
    destroyed rows would be exactly that power, handed to either party, over a
    transcript that is the record of a deal between them. Erasure still has
    one path in this fleet, ``user.deleted`` into
    :class:`~stapel_chat.gdpr.ChatGDPRProvider`.

    **New messages show normally.** The mark is a floor on
    ``Message.created_at``, never a state on a message, so the thread keeps
    working the instant after it is set: the next line either side writes is
    after the mark and is listed, counted and previewed like any other.

    Clearing again simply **moves the mark forward** — the call is not
    idempotent and is not meant to be, because "clear history" means "from
    here", and a second call from a person looking at a thread they have
    written in since is a second, later here. It always returns the mark it
    wrote.

    No system line is posted, and that asymmetry with a departure
    (:func:`leave_conversation`) is the point: a departure is announced
    because the counterpart is otherwise left facing silence they cannot
    explain, while clearing changes nothing the counterpart can observe —
    announcing it in the shared transcript would be the leak, not the courtesy.
    The one thing sent is :data:`~stapel_chat.realtime.SIGNAL_CLEARED`, on the
    clearer's OWN inbox stream, so their other tabs drop the bubbles they hold.
    """
    now = timezone.now()
    with transaction.atomic():
        stamped = ConversationParticipant.objects.filter(
            conversation=conversation, user=user
        ).update(cleared_at=now)
        if not stamped:
            return None
        # After commit: the row that decides what this reader is served has to
        # be durable before a socket is told to drop what it is holding.
        transaction.on_commit(
            lambda: is_listed(conversation.pk)
            and realtime.broadcast_cleared(conversation.pk, user.pk, now)
        )
    return now


def cleared_at_of(conversation, user):
    """``user``'s own mark on ``conversation``, or ``None`` — ONE query.

    The per-row read, for callers holding no participant row (the socket's
    replay is the one in this package). Either argument may be an instance or
    a bare id, because the caller that needs this most — a consumer — has ids
    and nothing else. A caller that already has the participant row reads
    ``participant.cleared_at`` off it instead; nothing here is worth a query
    somebody already paid for.
    """
    return (
        ConversationParticipant.objects.filter(
            conversation_id=getattr(conversation, "pk", conversation),
            user_id=getattr(user, "pk", user),
        )
        .values_list("cleared_at", flat=True)
        .first()
    )


def history_bounds(participant, conversation=None) -> dict:
    """What bounds ``participant``'s view of their conversation, as the keyword
    arguments :func:`visible_messages` takes: their own cleared mark, and the
    position they were cut off at (:mod:`stapel_chat.cutoff`)."""
    return {
        "cleared_at": participant.cleared_at if participant is not None else None,
        "cut_seq": cutoff.cut_of(participant, conversation),
    }


def bounds_of(conversation_id, user_id) -> dict:
    """:func:`history_bounds` for a caller holding only ids (the replay)."""
    return history_bounds(
        ConversationParticipant.objects.select_related("conversation")
        .filter(conversation_id=conversation_id, user_id=user_id)
        .first()
    )


def visible_messages(qs, *, cleared_at, cut_seq=None):
    """``qs`` as the holder of ``cleared_at`` is served it.

    ONE rule, read by the history endpoint, the single-message read and the
    socket's replay, so a message that is off a person's list cannot come back
    through another door. A null mark returns the queryset untouched — never a
    comparison against null, which would empty it.

    ``cut_seq`` bounds the other end, on ``rev_seq``: a message changed after
    the reader was cut off is gone from their view with the change, because the
    row no longer holds what they had seen.
    """
    if cut_seq is not None:
        qs = qs.filter(rev_seq__lte=cut_seq)
    if cleared_at is None:
        return qs
    return qs.filter(created_at__gt=cleared_at)


def with_viewer_cleared_at(qs, *, viewer):
    """Annotate ``viewer_cleared_at`` (never null — see :func:`_history_floor`)
    on a conversation queryset, once per page and once per queryset.

    The page-level twin of :func:`cleared_at_of`: one subquery for a whole
    inbox, which the unread count and the last-line annotation then both point
    their own subqueries at. Re-annotating is a no-op so the two callers can
    each ask without knowing whether the other did.
    """
    if "viewer_cleared_at" in qs.query.annotations:
        return qs
    return qs.annotate(
        viewer_cleared_at=Coalesce(
            Subquery(
                ConversationParticipant.objects.filter(
                    conversation=OuterRef("pk"), user=viewer
                ).values("cleared_at")[:1],
                output_field=DateTimeField(),
            ),
            Value(_history_floor(), output_field=DateTimeField()),
            output_field=DateTimeField(),
        )
    )


#: A ceiling no journal reaches: the SQL spelling of "not cut off".
_NO_CEILING = 2**63 - 1


def with_viewer_cut_seq(qs, *, viewer):
    """Annotate ``viewer_cut_seq``, the page-level twin of
    :func:`cutoff.cut_of`. Not added where nobody can be cut off, so those
    pages keep the query they had."""
    if "viewer_cut_seq" in qs.query.annotations:
        return qs
    kinds = cutoff.kinds_in_force()
    if not kinds:
        return qs
    return qs.annotate(
        viewer_cut_seq=Coalesce(
            Subquery(
                ConversationParticipant.objects.filter(
                    conversation=OuterRef("pk"), user=viewer,
                    conversation__kind__in=kinds,
                    conversation__membership=Membership.EXPLICIT,
                ).values("cut_seq")[:1],
                output_field=BigIntegerField(),
            ),
            Value(_NO_CEILING, output_field=BigIntegerField()),
            output_field=BigIntegerField(),
        )
    )


def _below_viewer_cut(messages, qs):
    """``messages``, a subquery over the conversations of ``qs``, bounded by
    the page's ``viewer_cut_seq``."""
    if "viewer_cut_seq" not in qs.query.annotations:
        return messages
    return messages.filter(rev_seq__lte=OuterRef("viewer_cut_seq"))


def with_viewer_activity(qs, *, viewer):
    """``(queryset, field)``: what orders ``viewer``'s list, newest first.

    ``updated_at`` moves with every message. In a conversation the viewer is
    cut off from it is replaced by the last message they still have, so
    neither the order nor the anchor tells that the others go on writing.
    """
    kinds = cutoff.kinds_in_force()
    if not kinds or not ConversationParticipant.objects.filter(
        user=viewer, cut_seq__isnull=False, conversation__kind__in=kinds
    ).exists():
        return qs, "updated_at"
    qs, last = _viewer_last_message_rows(qs, viewer=viewer)
    return qs.annotate(
        viewer_activity_at=Case(
            When(viewer_cut_seq=_NO_CEILING, then=F("updated_at")),
            default=Coalesce(Subquery(last.values("created_at")[:1]), "created_at"),
            output_field=DateTimeField(),
        )
    ), "viewer_activity_at"


# ── Editing and deletion ────────────────────────────────────────────────


@cutoff.asks_again
def edit_message(*, message: Message, editor, body: str) -> Message:
    """Replace a message's body, stamp ``edited_at``, re-journal it.

    The edit takes a **fresh** ``rev_seq``. That is the whole mechanism: a
    client that was offline when the edit happened has already acknowledged
    the message's original ``seq``, so nothing anchored on ``seq`` would ever
    reach it again. Anchored on ``rev_seq``, the edited row is simply part of
    the next replay.
    """
    from .conf import chat_settings

    if message.deleted_at is not None:
        raise MessageGone("this message has been deleted")
    if message.hidden_at is not None:
        raise MessageHidden()
    if message.kind != MessageKind.TEXT:
        raise NotEditable("system lines are not editable")
    if message.sender_id is None or str(message.sender_id) != str(editor.pk):
        raise NotAuthor("only the author may edit a message")
    require_can_post(message.conversation, editor)
    # New text is a delivery, so everything that refuses a send applies.
    readers = _refuse_write(message.conversation, editor)
    window = int(chat_settings.EDIT_WINDOW_S or 0)
    if window > 0:
        age = (timezone.now() - message.created_at).total_seconds()
        if age > window:
            raise NotEditable("the edit window for this message has closed")

    with mutate_and_emit() as emit:
        # The checks above ran on the caller's instance; a hide, a delete or
        # a close may have committed since. Decide again on the locked rows.
        _refuse_if_closed(_lock_conversation(message.conversation_id))
        message = _lock_message(message.pk)
        if message.deleted_at is not None:
            raise MessageGone("this message has been deleted")
        if message.hidden_at is not None:
            raise MessageHidden()
        conv, rev = _allocate_seq(message.conversation_id, readers)
        message.body = body
        message.edited_at = timezone.now()
        message.rev_seq = rev
        message.save(update_fields=["body", "edited_at", "rev_seq"])
        emit("chat.message.edited", _message_payload(message, conv), key=str(conv.pk))
        _schedule_fanout(message, conv, readers)
    return message


@cutoff.asks_again
def delete_message(*, message: Message, actor, hard: bool = False) -> Message:
    """Turn a message into a **tombstone** and re-journal it.

    Not a removal. The row keeps its ``id``, its ``seq`` and its place in the
    order; ``body`` and ``attachments`` are emptied and ``deleted_at`` is
    stamped. It then goes out again under a fresh ``rev_seq``, which is what
    lets every client cache, service worker and offline database learn *which
    id to purge*. A row that vanished from the table would leave those copies
    in place forever — a delete that deletes nothing on the only machines that
    still show the message.

    Deleting an already-deleted message is idempotent (no new sequence, no
    second event): a retried delete must not consume journal positions.

    ``hard=True`` is reserved for the erasure path (GDPR), which owns the one
    reason a row may actually leave the table.
    """
    if message.sender_id is None or str(message.sender_id) != str(actor.pk):
        raise NotAuthor("only the author may delete a message")
    if message.deleted_at is not None:
        return message
    if is_room(message.conversation) and message.conversation.state == RoomState.CLOSED:
        raise RoomClosed()
    # Not `_refuse_write`: taking back one's own words crosses a block. Whoever
    # is cut off from a group changes nothing in it, a delete included.
    _refuse_disabled_kind(message.conversation, actor)
    readers = cutoff.ask(message.conversation, actor)
    cutoff.refuse_writer(message.conversation, readers, actor)
    return _tombstone(message, readers)


@cutoff.asks_again
def retract_system_message(message: Message) -> Message:
    """Take a system line back for everyone, on behalf of nobody.

    The server's own line, posted by :func:`post_system_message`, ends as an
    ordinary deletion does (:func:`delete_message`). Its ``client_msg_id`` is
    freed as well, so the same key posts a new line. A line somebody wrote is
    theirs to delete: :class:`NotAuthor`. Repeating it changes nothing. A closed
    room does not stand in the way, as it does not when a line is posted. No
    HTTP route or socket frame leads here.
    """
    if message.sender_id is not None or message.kind != MessageKind.SYSTEM:
        raise NotAuthor("only a system line is retracted; its author deletes a message")
    if message.deleted_at is not None:
        return message
    return _tombstone(message, cutoff.ask(message.conversation))


def _tombstone(message: Message, readers: cutoff.Readers) -> Message:
    """The write both deletions share: empty the row, journal it again, emit
    ``chat.message.deleted`` and fan it out."""
    with mutate_and_emit() as emit:
        # Re-decided on the locked rows (see edit_message): a close that
        # committed first refuses, a delete that committed first is this one.
        conv = _lock_conversation(message.conversation_id)
        if message.sender_id is not None:
            _refuse_if_closed(conv)
        message = _lock_message(message.pk)
        if message.deleted_at is not None:
            return message
        conv, rev = _allocate_seq(message.conversation_id, readers)
        message.body = ""
        message.attachments = []
        message.deleted_at = timezone.now()
        message.rev_seq = rev
        fields = ["body", "attachments", "deleted_at", "rev_seq"]
        if message.kind == MessageKind.SYSTEM:
            message.client_msg_id = ""
            fields.append("client_msg_id")
        message.save(update_fields=fields)
        _emit_message_deleted(emit, message, conv, message.deleted_at)
        _schedule_fanout(message, conv, readers)
    return message


# ── Erasure (the one path that may unmake authored content) ─────────────


@cutoff.asks_again
def erase_user_messages(user_id) -> int:
    """Turn every message a user wrote into an **anonymous tombstone**.

    The erasure path, called from the GDPR provider. It used to be
    ``Message.objects.filter(sender_id=...).delete()``, and that was wrong in
    two ways at once. It dropped revisions a replaying client still expected,
    and — the part that matters for the person exercising the
    right — it removed the rows from the server while leaving every copy on
    every other participant's device, because nothing told those devices which
    ids had ceased to exist.

    A tombstone erases *and* propagates: body gone, attachments gone, sender
    detached, and a fresh ``rev_seq`` so the next replay hands every client the
    ids to purge. Content is destroyed either way; only this way does the
    destruction travel.

    Sequences are reserved as one contiguous block per conversation — one lock
    per thread rather than one per message, and distinct positions so the
    socket's per-seq deduplication does not swallow all but the first frame.

    Each message emits ``chat.message.deleted``, with ``sender_id`` null: the
    copies kept outside chat go by its id. A message that is a tombstone already
    is left alone, so a repeated erasure emits nothing.
    """
    touched = 0
    conv_ids = list(
        Message.objects.filter(sender_id=user_id, deleted_at__isnull=True)
        .values_list("conversation_id", flat=True)
        .distinct()
    )
    now = timezone.now()
    for conv_id in conv_ids:
        # The other person's erasure may take a direct thread, and these
        # messages with it, at any point before the lock.
        conv = Conversation.objects.filter(pk=conv_id).first()
        if conv is None:
            continue
        readers = cutoff.ask(conv, leaving=user_id)
        with mutate_and_emit() as emit:
            conv = Conversation.objects.select_for_update().filter(pk=conv_id).first()
            if conv is None:
                continue
            rows = list(
                Message.objects.filter(
                    conversation_id=conv_id, sender_id=user_id, deleted_at__isnull=True
                ).order_by("seq")
            )
            if not rows:
                continue
            base = conv.last_seq
            cutoff.store(conv, readers, base)
            conv.last_seq = base + len(rows)
            conv.save(update_fields=["last_seq", "updated_at"])
            for offset, msg in enumerate(rows, start=1):
                # A save, not a queryset update: the tombstone releases the
                # claim on the CDN's copy of the content with it, or the bytes
                # outlive the right that was exercised over them.
                msg.body = ""
                msg.attachments = []
                msg.sender_id = None
                msg.deleted_at = now
                msg.rev_seq = base + offset
                msg.save(update_fields=[
                    "body", "attachments", "sender", "deleted_at", "rev_seq",
                ])
                _emit_message_deleted(emit, msg, conv, now)
            recipients = readable_recipients(
                conv,
                [u for u in _participant_ids(conv) if u not in readers.outside],
            )
            for msg in rows if readers.live else ():
                transaction.on_commit(
                    (lambda m, c, r: lambda: realtime.broadcast_message(
                        m, c, participant_ids=r
                    ))(msg, conv, recipients)
                )
            touched += len(rows)
    # Membership and empty-thread cleanup belong to the caller (the GDPR
    # provider), which knows the order those steps have to happen in.
    return touched


# ── Activity states (ephemeral, nothing is written) ─────────────────────


def announce_activity(*, conversation: Conversation, user, state: str) -> dict:
    """Fan out "typing…" (or any registered state) to the conversation.

    Nothing is persisted and nothing is owed to a participant who is not
    connected — this is the Signal primitive in its purest form. The returned
    dict is the resolved ``{state, ttl_s}``; an unregistered state raises
    :class:`~stapel_chat.activity.UnknownActivityState`.
    """
    resolved = resolve_activity(state)
    if not _may_signal(conversation, user):
        return resolved
    realtime.broadcast_activity(
        conversation.pk, user.pk, resolved["state"], resolved["ttl_s"]
    )
    return resolved


# ── Read markers + unread ───────────────────────────────────────────────


def mark_read(*, conversation: Conversation, user, upto_seq: int) -> bool:
    """Advance ``user``'s read marker to ``upto_seq``; a lower number is ignored.

    Returns True if the marker moved — and, when it did, fans out a
    ``chat.read`` receipt. The receipt is a Signal, not an event: the durable
    truth is the participant row, which every conversation response already
    carries, so a subscriber who was away reads the marker instead of being
    owed a replay of it.

    The marker stops at the thread's ``last_seq``, and a receipt never crosses
    a block in a direct thread (:func:`_advance_marker`).
    """
    return _advance_marker(
        conversation, user, upto_seq, "last_read_seq", realtime.broadcast_read
    )


def _advance_marker(conversation, user, upto_seq, field, broadcast) -> bool:
    """Move one of the caller's markers forward, and tell the thread.

    Clamped to the conversation's ``last_seq``, read from the row: a client
    names the number, and one past the end would cover messages nobody has
    written yet. For somebody cut off the end is where they were cut. Between a
    pair separated by a block or the workspace boundary the row still moves (it
    drives the caller's own unread count) and the receipt is withheld, also
    while neither can be asked.
    """
    last_seq = (
        Conversation.objects.filter(pk=conversation.pk)
        .values_list("last_seq", flat=True)
        .first()
    )
    row = ConversationParticipant.objects.filter(conversation=conversation, user=user)
    cut_seq = cutoff.cut_of(row.first(), conversation) if cutoff.governs(conversation) else None
    upto = min(int(upto_seq), last_seq or 0)
    if cut_seq is not None:
        upto = min(upto, cut_seq)
    moved = row.filter(**{f"{field}__lt": upto}).update(**{field: upto})
    if not moved and row.filter(**{f"{field}__gt": last_seq or 0}).exists():
        # Stored before markers were bounded. The lock keeps a message being
        # written now, and its marker, from looking like one of those.
        with transaction.atomic():
            end = _lock_conversation(conversation.pk).last_seq
            return bool(row.filter(**{f"{field}__gt": end}).update(**{field: upto}))
    if moved and _may_signal(conversation, user):
        broadcast(conversation, user.pk, upto)
    return bool(moved)


def mark_delivered(*, conversation: Conversation, user, upto_seq: int) -> bool:
    """Advance ``user``'s **delivery** marker; a lower number is ignored.

    Delivered is a weaker fact than read and a real one: the recipient's
    client holds the message, nobody has looked at it. Keeping the two apart
    is what lets a UI draw one tick and two, and it is the client — not the
    server — that knows the difference, which is why this is an explicit call
    rather than something inferred from a socket being open.

    Bounded and withheld exactly as :func:`mark_read` is.
    """
    return _advance_marker(
        conversation, user, upto_seq, "last_delivered_seq",
        realtime.broadcast_delivered,
    )


def unread_count(*, conversation: Conversation, participant: ConversationParticipant) -> int:
    """Messages newer than ``participant``'s read marker, authored by someone
    else. System lines (null sender) are excluded — they never raise a badge —
    and so are tombstones: a message that was deleted before you got to it
    must not leave a badge you can never clear by reading anything. And so is
    everything this participant cleared (:func:`clear_conversation`): a badge
    that outlived the messages behind it is a badge nothing can clear, because
    opening the thread shows none of what it is counting."""
    return (
        visible_messages(
            Message.objects.filter(
                conversation=conversation, seq__gt=participant.last_read_seq
            ),
            **history_bounds(participant, conversation),
        )
        .filter(sender__isnull=False, deleted_at__isnull=True, hidden_at__isnull=True)
        .exclude(sender_id=participant.user_id)
        .count()
    )


# ── Finding one conversation in an inbox ────────────────────────────────


def _unread_rows(*, viewer):
    """The messages that make a conversation unread FOR ``viewer``.

    ONE definition for the count on every row AND for the ``unread=true``
    filter — a chip that filtered on a different rule than the badge counts on
    is how a list ends up showing rows with no badge on them. It restates
    :func:`unread_count` for a whole page (that one takes a concrete
    participant row; this one an ``OuterRef``), and the two are pinned against
    each other in ``tests/test_inbox_search.py``.

    Anchored on the ``viewer_last_read_seq`` and ``viewer_cleared_at``
    annotations (:func:`with_viewer_unread`), so it is a subquery per PAGE,
    not per row.
    """
    return Message.objects.filter(
        conversation=OuterRef("pk"),
        seq__gt=OuterRef("viewer_last_read_seq"),
        # The cleared floor, as the page's annotation rather than a second
        # subquery: it is the same column `unread_count` reads off the
        # participant row, and it is never null there (see `_history_floor`),
        # so a person who cleared nothing is bounded by an instant no message
        # is at or before.
        created_at__gt=OuterRef("viewer_cleared_at"),
        sender__isnull=False,
        deleted_at__isnull=True,
        hidden_at__isnull=True,
    ).exclude(sender_id=viewer.pk)


def with_viewer_unread(qs, *, viewer):
    """Annotate ``viewer_unread`` on a conversation queryset.

    Two subqueries for a whole page — the read marker, then the count over it —
    where :func:`unread_count` is one query per conversation. The list view
    reads the annotation, and a fifty-row inbox stops costing fifty counts.
    :func:`conversation_to_dto` falls back to the per-row call when it is
    handed a conversation nobody annotated (the single-conversation reads).
    """
    qs = with_viewer_cut_seq(qs, viewer=viewer)
    marked = with_viewer_cleared_at(qs, viewer=viewer).annotate(
        viewer_last_read_seq=Coalesce(
            Subquery(
                ConversationParticipant.objects.filter(
                    conversation=OuterRef("pk"), user=viewer
                ).values("last_read_seq")[:1],
                output_field=BigIntegerField(),
            ),
            Value(0),
            output_field=BigIntegerField(),
        )
    )
    counted = (
        _below_viewer_cut(_unread_rows(viewer=viewer), qs)
        .order_by()
        .values("conversation")
        .annotate(n=Count("id"))
        .values("n")
    )
    return marked.annotate(
        viewer_unread=Coalesce(
            Subquery(counted, output_field=IntegerField()),
            Value(0),
            output_field=IntegerField(),
        )
    )


# ── The last line an inbox row draws ─────────────────────────────────────

#: Most characters an inbox preview carries. A row is one line on a phone; the
#: bytes past it are paid for by every row on every page load and rendered by
#: none of them. A client that wants the whole message opens the thread.
PREVIEW_MAX_CHARS = 140


def system_line_label(body: str) -> str | None:
    """The words this deployment gave a system marker — or ``None``.

    A system line's body is machine vocabulary the HOST renders
    (``chat.support.resolved``, ``video.call.ended:188``): this module does not
    own those words in any language, so it ships no labels and the registry
    (``STAPEL_CHAT['SYSTEM_LINE_LABELS']``) is empty out of the box. A marker
    with no label draws nothing on a row and is found by no search — both from
    the one rule in :func:`drawn_last_line`.

    A marker may carry an argument after a colon; the label is looked up on
    the exact body first and then on the part before the colon, and it is
    static text (the argument is never interpolated — a module that formatted
    "188" into a sentence would be inventing the sentence).
    """
    from .conf import chat_settings

    labels = chat_settings.SYSTEM_LINE_LABELS or {}
    if not labels:
        return None
    marker = (body or "").strip()
    label = labels.get(marker)
    if label is None and ":" in marker:
        label = labels.get(marker.split(":", 1)[0])
    return (label or "").strip() or None


def drawn_last_line(*, kind: str, body: str, deleted: bool) -> str | None:
    """THE text an inbox row draws for its last line, or ``None``.

    ONE definition for the preview on every row AND for what
    ``?search=`` matches on the last line — the same shape as
    :func:`_unread_rows` and the unread chip. A row that comes back for a word
    nobody can see on it reads as a bug in the search box; a row that draws a
    word the search will not find reads as the same bug from the other side.

    ``None`` for a tombstone (the row draws "deleted", never the withdrawn
    body), for an attachment-only message (no text at all — the bubble is the
    picture), and for a system marker this deployment gave no words to.
    """
    if deleted:
        return None
    if kind == MessageKind.SYSTEM:
        return system_line_label(body)
    return (body or "").strip() or None


#: Every value :func:`last_line_reason` can return besides ``None``: the
#: closed set ``LastMessageResponse.preview_reason`` declares in the schema.
#: A new reason is added here, in the function and in the changelog together.
PREVIEW_REASONS = ("deleted", "hidden", "attachment", "system")


def last_line_reason(
    *, kind: str, body: str, deleted: bool, has_attachments: bool,
    hidden: bool = False,
) -> str | None:
    """Why :func:`drawn_last_line` returned ``None`` for this message.

    ``body_preview: null`` collapses three cases a client cannot tell apart on
    the wire: a tombstone, a message with no body at all, and a system marker
    this deployment gave no words. A row that would have said "Message
    deleted" was saying "Attachment" instead — right for the common case,
    wrong (and worse, never "deleted") for the other. This names which one:

    - ``"deleted"``: a tombstone — the withdrawn body is never drawn.
    - ``"hidden"``: hidden by moderation — drawn like a tombstone for
      everyone, its author included (the list is not a per-viewer surface).
    - ``"attachment"``: no body, but the message carries attachments — the
      bubble is the picture, not a line of text.
    - ``"system"``: a system marker with no label
      (``STAPEL_CHAT['SYSTEM_LINE_LABELS']``) — machine vocabulary this
      module owns in no language.
    - ``None``: :func:`drawn_last_line` returned words — ``body_preview`` has
      something to show and there is nothing to explain.

    A body-less, attachment-less, non-deleted text message cannot exist over
    the API (``post_message`` refuses it), so that shape falls through to
    ``None`` rather than inventing a fourth reason for it.
    """
    if hidden:
        return "hidden"
    if deleted:
        return "deleted"
    if kind == MessageKind.SYSTEM:
        return None if system_line_label(body) else "system"
    if not (body or "").strip():
        return "attachment" if has_attachments else None
    return None


def last_line_attachments(
    *, attachments, deleted: bool
) -> tuple[tuple[str, ...], int]:
    """The marks an inbox row draws for its last line: ``(types, count)``.

    ``preview_reason: "attachment"`` says the last line is a file rather than
    words, and says nothing about WHICH — so an inbox draws one generic clip
    for a photo, a voice note and a PDF alike, and the row that says the most
    at a glance in every messenger people actually use says the least here.
    This is the same projection discipline as :func:`drawn_last_line`: enough
    to PAINT the row, never enough to stand in for the thread.

    ``types`` is the DISTINCT types **in order of appearance** — ``image`` /
    ``gif`` / ``video`` / ``audio`` / ``file``, or whatever else this
    deployment registered (:mod:`stapel_chat.attachments` is an open
    registry, so this list is not an enum and a client must fall back rather
    than switch exhaustively). Order of appearance and not sorted: the first
    attachment is the one the bubble leads with, so the first icon on the row
    is the one the reader is about to see. Distinct, because six photos are
    one kind of row and the *number* of them is `count`'s job.

    ``count`` is how many attachments the message carries — the total, not the
    number of distinct types, which is what a ``+N`` next to two icons has to
    be counting.

    Read from the message's OWN stored descriptors. There is no CDN call here
    and there must never be one: the list reads a whole page in one query
    (:func:`with_last_message` carries
    ``last_message_attachments`` for exactly this), and a describe per row
    would put the fifty requests back that this whole projection exists to
    delete. A `type` is stamped at store time by
    :func:`~stapel_chat.attachments.normalize_attachment`, so nothing here
    re-derives one; the bare-string and missing-type shapes are still read as
    ``file`` because pre-0.3 rows are in live databases.

    A TOMBSTONE draws nothing. `delete_message` empties the list, so the
    stored descriptors already say so — the flag is honoured anyway because a
    withdrawn message leaking "and it had 3 photos" is the one failure this
    projection must not have, and rows deleted before tombstones emptied
    attachments are in the same live databases.
    """
    if deleted or not attachments:
        return (), 0
    types: list[str] = []
    count = 0
    for raw in attachments:
        count += 1
        if isinstance(raw, str):
            kind = "file"
        elif isinstance(raw, dict):
            kind = raw.get("type") or "file"
        else:
            kind = "file"
        if kind not in types:
            types.append(kind)
    return tuple(types), count


def preview_of(text: str | None) -> str | None:
    """``text`` as a single plain line of at most :data:`PREVIEW_MAX_CHARS`."""
    if not text:
        return None
    from django.utils.text import Truncator

    flat = " ".join(str(text).split())
    if not flat:
        return None
    return Truncator(flat).chars(PREVIEW_MAX_CHARS)


def _last_line_q(*, needle: str) -> Q:
    """What makes a row's LAST line match ``needle`` — the SQL half of
    :func:`drawn_last_line`, over the very columns the preview is built from
    (the ``last_message_*`` annotations of :func:`with_last_message`).

    Matching the annotations rather than a second subquery of its own is what
    makes "the preview and the search agree" a fact instead of a promise: the
    text this reads IS the text the row ships. The label half is a lookup over
    the settings registry rather than a column (labels are not in this
    database), so it lands as an explicit body list. With no labels configured
    — the default — this is exactly the 0.8.2 rule: a live, authored body,
    matched case-insensitively.
    """
    from .conf import chat_settings

    matches = Q(
        last_message_sender_id__isnull=False,
        last_message_deleted_at__isnull=True,
        last_message_hidden_at__isnull=True,
        last_message_body__icontains=needle,
    )
    lowered = needle.lower()
    labelled = Q()
    for marker, label in (chat_settings.SYSTEM_LINE_LABELS or {}).items():
        if label and lowered in str(label).lower():
            labelled |= Q(last_message_body=marker) | Q(
                last_message_body__startswith=f"{marker}:"
            )
    if labelled:
        matches |= (
            Q(
                last_message_kind=MessageKind.SYSTEM,
                last_message_deleted_at__isnull=True,
            )
            & labelled
        )
    return matches


def _without_retracted_lines(messages):
    """``messages`` less the deleted system lines, which are never the last
    line of a thread: there is nothing of them to show. A deleted message
    somebody wrote stays, and reads as deleted."""
    return messages.exclude(kind=MessageKind.SYSTEM, deleted_at__isnull=False)


def _last_message_rows():
    """The one message an inbox row draws: the thread's NEWEST message, deleted
    system lines aside (:func:`_without_retracted_lines`).

    Newest by ``seq``, and deliberately not ``seq == conversation.last_seq``:
    that counter is shared with the revision journal (:func:`_allocate_seq`
    hands out one sequence for both roles), so the moment anything in a thread
    is edited or deleted, ``last_seq`` is a number no message carries. A row
    matched on it would go blank — and silently un-searchable by its own last
    line — for exactly the threads people have been using most.
    """
    return _without_retracted_lines(
        Message.objects.filter(conversation=OuterRef("pk"))
    ).order_by("-seq")


def _viewer_last_message_rows(qs, *, viewer):
    """``(queryset, rows)``: :func:`_last_message_rows` bounded by what
    ``viewer`` still has, and ``qs`` carrying the bounds those rows point at."""
    last = _last_message_rows()
    if viewer is not None:
        qs = with_viewer_cut_seq(with_viewer_cleared_at(qs, viewer=viewer), viewer=viewer)
        last = last.filter(created_at__gt=OuterRef("viewer_cleared_at"))
        last = _below_viewer_cut(last, qs)
    return qs, last


def with_page_rows(page, *, viewer) -> None:
    """Give the conversations of one page what their rows draw: the unread
    count and the last line (:func:`with_viewer_unread`,
    :func:`with_last_message`), set on the objects as those annotations.

    One query over the page's ids. On the list's own queryset these subqueries
    run for every conversation the reader has, before the page is cut.
    """
    by_pk = {conv.pk: conv for conv in page}
    if not by_pk:
        return
    qs = Conversation.objects.filter(pk__in=by_pk)
    qs = with_last_message(with_viewer_unread(qs, viewer=viewer), viewer=viewer)
    for row in qs.order_by().values("pk", *qs.query.annotations):
        conv = by_pk[row.pop("pk")]
        for name, value in row.items():
            setattr(conv, name, value)


def with_last_message(qs, *, viewer=None):
    """Annotate the row's last message onto a conversation queryset.

    ``viewer`` is who the row is being drawn FOR. Hand it over and the last
    line is the newest message that viewer still has
    (:func:`clear_conversation`) — a thread they cleared to the end draws the
    same blank row a thread nobody has written in draws, which is exactly what
    "the history is gone, for me" looks like on an inbox. It is optional only
    so a caller with no viewer at all (a codegen probe, an admin read) is not
    forced to invent one; every user-facing listing passes it, and ``?search=``
    is carried along for free because :func:`_last_line_q` matches these very
    annotations rather than a subquery of its own — a cleared line cannot be
    found by words it no longer draws.

    Seven correlated subqueries in the SELECT the list already runs — the
    same budget as :func:`with_viewer_unread`, which is the whole point: the
    alternative a client is otherwise driven to is ``GET /messages?limit=1``
    per row, and a fifty-row inbox does not get to be fifty requests. Each is
    the first row of the ``(conversation, seq)`` index, read backwards.

    The raw body, the deletion stamp and the attachments list are annotated,
    not the preview or its reason: the text a row DRAWS is decided once, in
    :func:`drawn_last_line`, and why a null one is null is decided once, in
    :func:`last_line_reason` — ``?search=`` reads these same columns
    (:func:`_last_line_q`), so the preview and the search cannot drift apart.
    :func:`~stapel_chat.views.conversation_to_dto` falls back to one query for
    a conversation nobody annotated (the single-conversation reads).

    The sender carries the user model's OWN primary-key field as its output
    field: a bare subquery over an FK column hands back whatever the driver
    stored (SQLite: a UUID with its dashes rubbed out), and an id a client
    cannot match against the participant list on the same row is worse than no
    id at all.
    """
    qs, last = _viewer_last_message_rows(qs, viewer=viewer)
    sender_pk = Message._meta.get_field("sender").target_field
    return qs.annotate(
        last_message_seq=Subquery(last.values("seq")[:1]),
        last_message_kind=Subquery(last.values("kind")[:1]),
        last_message_body=Subquery(last.values("body")[:1]),
        last_message_deleted_at=Subquery(last.values("deleted_at")[:1]),
        last_message_hidden_at=Subquery(last.values("hidden_at")[:1]),
        last_message_sender_id=Subquery(
            last.values("sender_id")[:1], output_field=sender_pk
        ),
        last_message_created_at=Subquery(last.values("created_at")[:1]),
        last_message_attachments=Subquery(last.values("attachments")[:1]),
    )


def last_message_of(conversation: Conversation, *, cleared_at=None, cut_seq=None):
    """The single message an inbox row would draw, or ``None`` — ONE query.

    The per-row read behind :func:`with_last_message`, for the reads that hold
    one conversation rather than a page (and free for a thread nobody has
    written in: ``last_seq`` is 0, so there is nothing to look up).

    ``cleared_at`` and ``cut_seq`` are the viewer's own (:func:`history_bounds`), which a caller that holds their
    participant row already has — passing the stamp rather than the user is
    what keeps this at one query. ``None`` means an unmarked reader, never
    "hide nothing on purpose": the caller is asked for the value precisely so
    that forgetting it is visible here as an argument nobody passed.
    """
    if not conversation.last_seq:
        return None
    return (
        visible_messages(
            _without_retracted_lines(
                Message.objects.filter(conversation=conversation)
            ),
            cleared_at=cleared_at, cut_seq=cut_seq,
        )
        .order_by("-seq")
        .first()
    )


def _subject_title_matches(qs, *, needle: str, viewer=None):
    """``(ids whose subject card matches, {(type, key, scope): resolution})``.

    A subject's title is not in this database — it belongs to whoever owns the
    subject — so matching it means resolving cards, which is a batched comm
    call per subject type. That is bounded twice: only conversations that carry
    a subject are scanned, and only ``SEARCH_SUBJECT_SCAN`` of them, newest
    first. Threads past the bound are still findable by name and by their last
    line; only the title match stops there, and it says so in the log rather
    than looking like an empty catalogue.

    The resolutions come back so the page that is about to be rendered reuses
    them instead of asking the same provider the same question twice.
    """
    from .conf import chat_settings
    from .subjects import card_matches, get_subject_types, resolve_cards

    limit = int(chat_settings.SEARCH_SUBJECT_SCAN or 0)
    if limit <= 0:
        return [], {}
    if "viewer_cut_seq" in qs.query.annotations:
        # A card is what the subject is now; see `subject_cards_for`.
        qs = qs.filter(viewer_cut_seq=_NO_CEILING)
    rows = list(
        qs.exclude(subject_type="")
        .exclude(subject_key="")
        .order_by("-updated_at")
        # updated_at rides along because this queryset is DISTINCT and Postgres
        # refuses to order a DISTINCT select by a column that is not in it.
        .values_list(
            "id", "subject_type", "subject_key", "updated_at", "scope_key"
        )[: limit + 1]
    )
    truncated = len(rows) > limit
    if truncated:
        rows = rows[:limit]
        logger.warning(
            "stapel_chat: inbox search scanned only the newest %d subject "
            "threads; older ones were matched by title, name and last line only "
            "(raise STAPEL_CHAT['SEARCH_SUBJECT_SCAN'] if that is too few)",
            limit,
        )
    resolved = resolve_cards(
        {(row[1], row[2], row[4]) for row in rows}, viewer_id=_card_viewer_id(viewer)
    )
    types = get_subject_types()
    ids = [
        row[0]
        for row in rows
        if card_matches(
            row[1],
            (resolved.get((row[1], row[2], row[4])) or {}).get("card"),
            needle,
            types,
        )
    ]
    return ids, resolved


def _search_inbox(qs, *, viewer, needle: str):
    """Narrow a conversation queryset to the rows a person could recognise by
    ``needle`` — ``(queryset, {(type, key): resolution})``.

    Four fields, and they are exactly the four an inbox row DRAWS: the
    conversation's own TITLE, WHO the thread is with (the counterpart's display
    name, over the user-model fields ``SEARCH_NAME_FIELDS`` names), WHAT it is
    about (the subject card's title), and the last line. A row cannot be found
    by a word that is nowhere on it, which is why ids, kinds and timestamps are
    not searched, and why the last line is matched only when the row would actually show it: a tombstone
    renders as "deleted" and a system line as machine vocabulary
    (``video.call.ended:188``), so neither is searchable text. "Would actually
    show it" is not a second opinion here: it is :func:`drawn_last_line`, the
    rule that also produces the row's ``last_message.body_preview``. A marker
    this deployment DID give words to (``SYSTEM_LINE_LABELS``) is drawn and
    found by those words; one it did not is neither drawn nor found.

    The match is a case-insensitive substring (``icontains``), and it FILTERS —
    the anchor pagination then pages the filtered set, so ``anchor`` /
    ``direction`` / ``limit`` mean exactly what they mean without a search.
    """
    needle = (needle or "").strip()
    if not needle:
        return qs, {}

    from .conf import chat_settings

    name_q = Q()
    for path in chat_settings.SEARCH_NAME_FIELDS or ():
        name_q |= Q(**{f"user__{str(path).strip()}__icontains": needle})

    # The title narrows `qs` like every other term: what the caller may list
    # was decided before this function was handed the queryset.
    matched = Q(title__icontains=needle)
    if name_q:
        matched |= Q(
            Exists(
                ConversationParticipant.objects.filter(conversation=OuterRef("pk"))
                .exclude(user_id=viewer.pk)
                .filter(name_q)
            )
        )
    # The LAST line — the newest message in the thread, not any older one that
    # happens to contain the word, and read off the very annotations the row's
    # `last_message.body_preview` is rendered from. `drawn_last_line` is the
    # rule; `_last_line_q` is its SQL half.
    if "last_message_seq" not in qs.query.annotations:
        qs = with_last_message(qs, viewer=viewer)
    matched |= _last_line_q(needle=needle)
    subject_ids, resolutions = _subject_title_matches(
        qs, needle=needle, viewer=viewer
    )
    if subject_ids:
        matched |= Q(id__in=subject_ids)
    return qs.filter(matched), resolutions


def filter_inbox(qs, *, viewer, search: str = "", unread_only: bool = False):
    """The conversation list's two filters, applied BEFORE pagination.

    Returns ``(queryset, {(subject_type, subject_key, scope_key): resolution})`` — the
    second is whatever the search already resolved, handed to
    :func:`subject_cards_for` so one request asks a card provider once.
    """
    if unread_only:
        if "viewer_unread" not in qs.query.annotations:
            qs = with_viewer_unread(qs, viewer=viewer)
        qs = qs.filter(viewer_unread__gt=0)
    return _search_inbox(qs, viewer=viewer, needle=search)


def journal_rows(
    *, conversation_id, after_seq: int, limit: int, cleared_at=None, cut_seq=None
):
    """Rows a resuming socket has not seen, ordered by ``rev_seq``.

    The replay source for :class:`~stapel_chat.consumers.ChatConsumer`.
    Anchored on ``rev_seq``, **not** ``seq``, so an old message edited or
    deleted while the client was away is part of the catch-up. Tombstones are
    included on purpose — that is the whole point of keeping them.

    ``cleared_at`` is the *subscriber's* own mark, and it belongs here for one
    reason: ``rev_seq`` is re-allocated on every edit, so a message from
    before the mark that somebody corrects afterwards would otherwise arrive
    on the socket of the person who cleared it — the one door left open by a
    rule applied to REST alone. Replay reads the same
    :func:`visible_messages` the history endpoint does.
    """
    return (
        visible_messages(
            Message.objects.filter(
                conversation_id=conversation_id, rev_seq__gt=after_seq
            ),
            cleared_at=cleared_at,
            cut_seq=cut_seq,
        )
        .select_related("conversation", "reply_to")
        .order_by("rev_seq")[:limit]
    )


# ── Support lifecycle ───────────────────────────────────────────────────


def support_queue(qs=None):
    """Unassigned, still-active support conversations (the operator queue),
    oldest first. ``qs`` lets a caller pre-scope (e.g. by SCOPE_PROVIDER)."""
    base = qs if qs is not None else Conversation.objects.all()
    return base.filter(
        kind=ConversationKind.SUPPORT,
        assigned_operator__isnull=True,
        support_status__in=[SupportStatus.OPEN, SupportStatus.PENDING],
    ).order_by("created_at")


def assign_operator(*, conversation: Conversation, operator) -> Conversation:
    """Assign ``operator`` to a support conversation (first-come).

    Idempotent for the same operator; a different operator on an
    already-assigned thread raises :class:`AlreadyAssigned`. Adds the operator
    as an ``operator`` participant, emits ``chat.support.assigned`` and posts a
    system line.
    """
    if conversation.kind != ConversationKind.SUPPORT:
        raise NotSupport("assign applies only to support conversations")
    with mutate_and_emit() as emit:
        conv = Conversation.objects.select_for_update().get(pk=conversation.pk)
        if conv.assigned_operator_id and conv.assigned_operator_id != operator.id:
            raise AlreadyAssigned("support conversation already assigned")
        already = conv.assigned_operator_id == operator.id
        conv.assigned_operator = operator
        conv.save(update_fields=["assigned_operator", "updated_at"])
        ConversationParticipant.objects.update_or_create(
            conversation=conv,
            user=operator,
            defaults={"role": ParticipantRole.OPERATOR},
        )
        if not already:
            emit(
                "chat.support.assigned",
                {
                    "conversation_id": str(conv.id),
                    "operator_id": str(operator.id),
                    "scope_key": conv.scope_key,
                },
                key=str(conv.id),
            )
    if not already:
        post_message(
            conversation=conv, sender=None, kind=MessageKind.SYSTEM,
            body=SYSTEM_MARKER_SUPPORT_ASSIGNED,
        )
    return conv


def set_support_status(
    *, conversation: Conversation, status: str, system_marker: str | None = None
) -> Conversation:
    """Set a support conversation's status (open/pending/resolved) and,
    optionally, post a system line marking the transition."""
    if conversation.kind != ConversationKind.SUPPORT:
        raise NotSupport("status applies only to support conversations")
    conversation.support_status = status
    conversation.save(update_fields=["support_status", "updated_at"])
    if system_marker:
        post_message(
            conversation=conversation, sender=None, kind=MessageKind.SYSTEM,
            body=system_marker,
        )
    return conversation


def resolve_support(*, conversation: Conversation) -> Conversation:
    """Mark a support conversation resolved."""
    return set_support_status(
        conversation=conversation,
        status=SupportStatus.RESOLVED,
        system_marker=SYSTEM_MARKER_SUPPORT_RESOLVED,
    )


def reopen_support(*, conversation: Conversation) -> Conversation:
    """Reopen a resolved support conversation back into the OPEN state."""
    return set_support_status(
        conversation=conversation,
        status=SupportStatus.OPEN,
        system_marker=SYSTEM_MARKER_SUPPORT_REOPENED,
    )


# ── Moderation seam (read half) ─────────────────────────────────────────


#: How stapel-classified names a chat message to stapel-moderation:
#: ``<conversation_id>:<message_id>``. The conversation half is not
#: decoration — it is what lets THAT package answer, off its own join table,
#: whether the reporter was in the thread; nobody can answer it from a bare
#: message id. This module accepts either spelling and, given the composite
#: one, checks that the halves agree.
MESSAGE_KEY_SEPARATOR = ":"


def _split_message_key(target_key) -> tuple:
    """``"<conversation_id>:<message_id>"`` -> (conversation_id, message_id).

    A bare id comes back as ``("", id)`` — both spellings are served, because
    the composite key is a composite's convention and a deployment without
    that composite has no conversation half to send.
    """
    text = str(target_key or "")
    if MESSAGE_KEY_SEPARATOR not in text:
        return "", text
    conversation_id, _, message_id = text.rpartition(MESSAGE_KEY_SEPARATOR)
    return conversation_id, message_id


def moderation_content(message_id) -> dict:
    """Return ``message_id``'s content for an external moderation module.

    The read half of the moderation seam, the ``*.moderation_content`` family
    (`listings.moderation_content`, `reviews.moderation_content`): identifiers
    travel on the bus, the content is fetched at the moment it is looked at,
    so a moderator opening a case hours later reads the message as it is now
    — including an edit made after the complaint was filed.

    **A tombstone is "gone", not "empty".** A deleted or erased message has
    an empty body by construction, and handing that back would show a
    moderator a blank card indistinguishable from a message that said
    nothing. It raises :class:`MessageNotFound` instead, which the moderation
    module renders as ``target_not_found`` — nothing is down, there is simply
    nothing left to look at. That is also the right answer after a GDPR
    erasure: the content is destroyed, and a moderation case must not become
    the one place it survives.

    ``message_id`` is either a bare message id or the composite key a
    composite uses to name a message (:data:`MESSAGE_KEY_SEPARATOR`); given
    the composite form, both halves must agree or the message is not this
    target.

    Attachment KEYS ride in ``media``; the module stores no bytes and the
    keys are opaque, so a console resolves them through the host's CDN. The
    ``chat_message`` policy therefore ships ``media: False`` — feeding opaque
    keys to a vision screener would only buy a refusal.

    Unguarded on purpose: this is a comm Function, and who may look at a
    case's content is the moderation module's ``can_view_content`` policy to
    answer, not a second gate here that would fail closed against it.
    """
    conversation_id, key = _split_message_key(message_id)
    try:
        message = (
            Message.objects.select_related("conversation").filter(pk=key).first()
        )
    except (ValueError, ValidationError) as exc:
        raise MessageNotFound(str(message_id)) from exc
    if message is None or message.deleted_at is not None:
        raise MessageNotFound(str(message_id))
    conv = message.conversation
    if conversation_id and str(conv.id) != conversation_id:
        # The two halves of a composite key must agree. A message quoted
        # under somebody else's conversation is not this target.
        raise MessageNotFound(str(message_id))
    return {
        "text": message.body,
        # A conversation has no title and a message has no declared language
        # — empty rather than invented (the family's convention).
        "title": "",
        "language": "",
        # A location has no CDN object behind it, so no media entry.
        "media": [
            key for key in (
                a if isinstance(a, str) else (a.get("key") if isinstance(a, dict) else None)
                for a in (message.attachments or [])
            ) if isinstance(key, str) and key
        ],
        # Null for a system line, which is exactly what makes "you cannot
        # report your own content" and "sanction the right person"
        # answerable — and unanswerable for a line nobody wrote.
        "author_id": str(message.sender_id) if message.sender_id else "",
        "url": "",
        "kind": message.kind,
        "conversation_id": str(conv.id),
        "conversation_kind": conv.kind,
        "scope_key": conv.scope_key,
        "seq": message.seq,
        "edited": message.edited_at is not None,
        "created_at": message.created_at.isoformat(),
        # Hidden content is still served: the moderator deciding about it is
        # exactly who must read it.
        "hidden": message.hidden_at is not None,
    }


def can_report_message(*, reporter_id, message_key) -> bool:
    """May ``reporter_id`` report this message? Only somebody who can read
    it where it is: a reader of its conversation (room access included),
    about a live, non-system message somebody else wrote. Guests never."""
    from django.contrib.auth import get_user_model

    if not reporter_id:
        return False
    conversation_id, key = _split_message_key(message_key)
    try:
        message = Message.objects.select_related("conversation").filter(pk=key).first()
        user = get_user_model().objects.filter(pk=reporter_id).first()
    except (ValueError, ValidationError):
        return False
    if message is None or user is None or message.deleted_at is not None:
        return False
    if conversation_id and str(message.conversation_id) != conversation_id:
        return False
    if message.sender_id is None or str(message.sender_id) == str(user.pk):
        return False
    from .access import AccessUnavailable

    conv = message.conversation
    try:
        if is_room(conv):
            room_participant(conv, user)
            return True
        if not gate.offered(Conversation.objects.filter(pk=conv.pk)).exists():
            return False
        cutoff.lift_quietly(user.pk, conv.pk)
        row = ConversationParticipant.objects.filter(
            conversation=conv, user=user, left_at__isnull=True
        ).first()
        if row is None:
            return False
        cut_seq = cutoff.cut_of(row, conv)
        return cut_seq is None or message.rev_seq <= cut_seq
    except (NotScopeMember, AccessUnavailable):
        return False


def apply_verdict(
    *, target_key: str, decision: str, reason_code: str = "",
    decided_at: str = "", scope_key: str = "",
) -> str:
    """Act on a stapel-moderation verdict about a chat message.

    ``rejected`` hides the message (source ``verdict``, the reason code as
    the reason); ``approved`` / ``dismissed`` lift a hide only a verdict put
    there — a moderator's own hide is theirs to lift. ``needs_review`` does
    nothing. Delivery is at-least-once, so a ``rejected`` decided at or
    before the message's last lift (``hide_lifted_at``) is a redelivery of an
    overridden decision and changes nothing. A ``scope_key``, when the event
    carries one, must be the message's own. Returns what happened:
    ``hidden`` / ``unhidden`` / ``noop`` / ``missing`` / ``foreign``.
    """
    from django.utils.dateparse import parse_datetime

    _conversation_id, key = _split_message_key(target_key)
    try:
        message = Message.objects.select_related("conversation").filter(pk=key).first()
    except (ValueError, ValidationError):
        message = None
    if message is None:
        return "missing"
    if scope_key and scope_key != message.conversation.scope_key:
        return "foreign"
    if decision == "rejected":
        if message.hidden_at is not None or message.deleted_at is not None:
            return "noop"
        if message.hide_lifted_at is not None:
            try:
                decided = parse_datetime(decided_at or "")
            except ValueError:
                decided = None
            if decided is None or decided <= message.hide_lifted_at:
                return "noop"
        hide_message(
            message=message, reason=reason_code, reason_code=reason_code,
            source=HIDE_SOURCE_VERDICT,
        )
        return "hidden"
    if decision in ("approved", "dismissed"):
        if message.hidden_at is None or message.hide_source != HIDE_SOURCE_VERDICT:
            return "noop"
        unhide_message(message=message, source=HIDE_SOURCE_VERDICT)
        return "unhidden"
    return "noop"


# ── Reads other modules need (comm) ─────────────────────────────────────

#: What :func:`message_for_user` answers.
READ_OK = "ok"
READ_DELETED = "deleted"
READ_HIDDEN = "hidden"
READ_CLEARED = "cleared"
READ_NOT_PARTICIPANT = "not_participant"
READ_NOT_FOUND = "not_found"
READ_UNAVAILABLE = "unavailable"


def message_for_user(message_id, user_id) -> dict:
    """What ``user_id`` may see of one message now: ``{"status", "message"}``.

    For a subscriber that holds the ids of a ``chat.message`` event and acts for
    one recipient, a push above all. ``message`` is the shape the socket's
    history replay carries (attachments in the reference form, no signed URL)
    plus ``conversation_kind``, ``scope_key`` and ``conversation_title``, and it
    is ``None`` in every answer but ``ok``:

    - ``deleted`` — a tombstone: deleted, erased with its author, or moved;
    - ``hidden`` — hidden by moderation. For everybody: its author and the
      moderators read it over REST;
    - ``cleared`` — the user cleared their history after it;
    - ``not_participant`` — the user does not read this conversation, or not
      this far: not in it, left it, out of its scope, refused by the room's
      policy, cut off before the message, an inactive or unknown account;
    - ``not_found`` — no such message: an unusable id, or it went with its
      conversation;
    - ``unavailable`` — whoever knows (the scope provider, the room's policy,
      the workspaces) did not answer. The only one worth asking again.

    Nothing here raises for what the ids name, so a handler cannot be sent into
    a retry loop by a message that is gone. No participant row is created and no
    read marker moves; a cut-off that no longer holds is removed from the user's
    row (:func:`cutoff.lift`), as on any read. A block does not hide what was
    sent before it, as in the history.
    """
    from django.contrib.auth import get_user_model

    def answer(status, message=None):
        return {"status": status, "message": message}

    try:
        msg = (
            Message.objects.select_related("conversation", "reply_to")
            .filter(pk=message_id).first()
        )
    except (ValueError, TypeError, ValidationError):
        msg = None
    if msg is None:
        return answer(READ_NOT_FOUND)
    try:
        user = get_user_model().objects.filter(pk=user_id).first()
    except (ValueError, TypeError, ValidationError):
        user = None
    if user is None or not user.is_active:
        return answer(READ_NOT_PARTICIPANT)
    conv = msg.conversation
    try:
        bounds = _bounds_for(conv, user)
        if bounds is None:
            return answer(READ_NOT_PARTICIPANT)
        cut_seq = bounds["cut_seq"]
        if cut_seq is not None and msg.rev_seq > cut_seq:
            # Ask before refusing; the mark may no longer hold.
            cutoff.lift(user.pk, conv.pk)
            bounds = _bounds_for(conv, user)
            cut_seq = bounds["cut_seq"] if bounds else 0
            if cut_seq is not None and msg.rev_seq > cut_seq:
                return answer(READ_NOT_PARTICIPANT)
    except Exception:  # noqa: BLE001 — an answer, so no handler retries blindly
        logger.warning(
            "stapel_chat: could not decide whether %s reads message %s",
            user.pk, msg.pk, exc_info=True,
        )
        return answer(READ_UNAVAILABLE)
    if bounds["cleared_at"] is not None and msg.created_at <= bounds["cleared_at"]:
        return answer(READ_CLEARED)
    if msg.deleted_at is not None:
        return answer(READ_DELETED)
    if msg.hidden_at is not None:
        return answer(READ_HIDDEN)
    return answer(READ_OK, {
        **_event_content(msg, conv, **bounds), "conversation_title": conv.title,
    })


def _bounds_for(conv: Conversation, user) -> dict | None:
    """:func:`history_bounds` of ``user`` where they read ``conv`` now, else
    ``None``: the socket's questions (:mod:`stapel_chat.gate`) without writing a
    room's row, and nobody who has left a thread. Raises for "could not find out"."""
    from .access import AccessChecker, access_of

    row = ConversationParticipant.objects.filter(conversation=conv, user=user).first()
    if is_room(conv):
        if not AccessChecker().can_read(user, conv, access_of(conv)):
            return None
    elif row is None or row.left_at is not None:
        return None
    if not gate.in_scope(conv, gate.handshake_request(None, user)):
        return None
    return history_bounds(row, conv)


def conversation_participants(conversation_ids) -> dict:
    """``[conversation_id, …] -> {id: {exists, kind, subject, participants}}``.

    The read stapel-classified stored ``initiator_id`` / ``counterparty_id``
    on its own row to avoid making, because chat exposed no way to ask *"is
    this user a party to this conversation"* — so a module that already knew
    the conversation id still had to keep its own copy of who was in it, and
    that copy could be wrong the moment anything changed here.

    **Batch, and it answers for every id it was asked about.** An id that names
    no conversation comes back ``{"exists": false}`` rather than being dropped,
    for the same reason ``classified.subject_cards`` answers a deleted listing
    with a ``gone`` card: the caller is holding that id for a reason and needs
    to be told it is dead, not left to infer it from an absence.

    Deliberately NOT a permission check. It answers *who is a party*; whether
    that means the caller may do a thing is the caller's rule, and a helper
    named ``can_x`` here would be this module deciding another module's policy.

    Somebody the conversation no longer reaches (:mod:`stapel_chat.cutoff`) is
    not a party: a caller that rings or notifies the parties must not reach
    them either. Raises :class:`WorkspaceCheckUnavailable` when that cannot be
    told, rather than answering with a list that is silently short.
    """
    wanted = [str(cid) for cid in (conversation_ids or []) if str(cid or "").strip()]
    if not wanted:
        return {}

    valid, out = [], {}
    for cid in wanted:
        try:
            uuid.UUID(cid)
        except (ValueError, AttributeError, TypeError):
            # A malformed id is "no such conversation", not a 500 — the same
            # rule moderation_content applies to a key that is not an id.
            out[cid] = {"exists": False, "kind": "", "subject_type": "",
                        "subject_key": "", "scope_key": "", "participants": []}
            continue
        valid.append(cid)

    rows = {
        str(c.id): c
        for c in Conversation.objects.filter(id__in=valid).prefetch_related(
            "participants"
        )
    }
    for cid in valid:
        conv = rows.get(cid)
        if conv is None:
            out[cid] = {"exists": False, "kind": "", "subject_type": "",
                        "subject_key": "", "scope_key": "", "participants": []}
            continue
        readers = cutoff.ask(conv)
        if not readers.answered:
            raise WorkspaceCheckUnavailable(f"the parties of {cid} are not confirmed")
        out[cid] = {
            "exists": True,
            "kind": conv.kind,
            "scope_key": conv.scope_key,
            "subject_type": conv.subject_type,
            "subject_key": conv.subject_key,
            "participants": [
                {"user_id": str(p.user_id), "role": p.role}
                for p in conv.participants.all()
                if readers.anchored and str(p.user_id) not in readers.outside
            ],
        }
    return out


def presence_for(conversations, viewer=None) -> dict:
    """``[Conversation, …] -> {user_id: {"online", "last_seen_at"}}``.

    One query for every participant of a whole page, the same shape of read as
    :func:`subject_cards_for` and for the same reason: a header that has to
    ask per conversation is a header that will be asked fifty times.

    ``viewer`` is who the answer is FOR. A guest — signed in far enough to
    pass ``IsAuthenticated``, with nobody having registered — is answered with
    an empty map, and the DTO then ships the offline default that every caller
    already renders (:mod:`stapel_chat.presence`). Omitting the argument keeps
    the unfiltered read for server-side callers; every HTTP path passes one.

    Somebody a block or the workspace boundary separates from the viewer is
    answered offline, also while neither can be asked. In a direct thread a
    separation that IS known adds ``seen_through``, ``{conversation id: the seq of their own
    last message there}``: what their markers in that thread show instead
    (``views.conversation_to_dto``). An outage adds nothing, or every direct
    thread's receipts would jump back with it.
    """
    from .presence import UNKNOWN, readable_by, snapshot

    user_ids = {
        str(p.user_id) for c in conversations for p in c.participants.all()
    }
    withheld: set = set()
    blocked: set = set()
    if viewer is not None:
        me = str(viewer.pk)
        others = {
            str(p.user_id)
            for c in conversations if c.kind == ConversationKind.DIRECT
            for p in c.participants.all() if str(p.user_id) != me
        }
        pairs = [(me, other) for other in others]
        try:
            hits = blocked_pairs(pairs)
            blocked = {other for other in others if frozenset((me, other)) in hits}
            withheld = blocked
        except BlockCheckUnavailable:
            withheld = others
        apart, unsure = _presence_withheld(conversations, me)
        if boundary.rule_applies():
            # Where a host's own rule keeps direct threads open, so do receipts.
            blocked = blocked | apart
        withheld = withheld | apart | unsure
    out = {}
    if viewer is None or readable_by(viewer):
        out = snapshot(user_ids - withheld)
    out.update({uid: dict(UNKNOWN) for uid in withheld})
    if blocked:
        threads = {
            (c.pk, str(p.user_id)): 0
            for c in conversations if c.kind == ConversationKind.DIRECT
            for p in c.participants.all() if str(p.user_id) in blocked
        }
        # Deleted and hidden messages count: writing them was still seeing.
        spoke = (
            Message.objects.filter(
                conversation__in={cid for cid, _ in threads}, sender__in=blocked
            )
            .order_by()
            .values_list("conversation", "sender")
            .annotate(last=Max("seq"))
        )
        threads.update({(cid, str(uid)): last for cid, uid, last in spoke})
        for (cid, uid), last in threads.items():
            out[uid].setdefault("seen_through", {})[cid] = last
    return out


def _presence_withheld(conversations, me: str) -> tuple[set, set]:
    """Whose presence ``me`` is not told on this page: with the workspace
    boundary on, everybody they share no active workspace with, whatever the
    conversation (rooms and support included); support customers once ``me`` no
    longer operates.
    ``(known, unsure)``, the second being whom nobody could answer for."""
    met, served = set(), set()
    shown, silent = set(), set()
    for c in conversations:
        everybody = {str(p.user_id) for p in c.participants.all()}
        (shown if gate.kind_enabled(c) else silent).update(everybody - {me})
        rows = {str(p.user_id): p.role for p in c.participants.all()}
        role = rows.pop(me, None)
        if c.kind == ConversationKind.SUPPORT and role == ParticipantRole.OPERATOR:
            served |= set(rows)
        met |= set(rows)
    known: set = set()
    # Somebody met only in threads of a disabled kind.
    unsure: set = silent - shown
    if met and boundary.boundary_on():
        try:
            known |= boundary.outside(boundary.PRESENCE, me, met)
        except WorkspaceCheckUnavailable:
            unsure |= met
    if served and boundary.support_ruled():
        try:
            known |= served if boundary.not_support([me]) else set()
        except WorkspaceCheckUnavailable:
            unsure |= served
    return known, unsure


def _card_viewer_id(viewer):
    """The ``viewer_id`` a scoped card call carries, or ``None`` for nobody."""
    if viewer is None or not getattr(viewer, "is_authenticated", False):
        return None
    return str(viewer.pk)


def subject_cards_for(conversations, resolved=None, viewer=None) -> dict:
    """``[Conversation, …] -> {conversation_id: resolution}`` — one call per
    subject type for the whole list, never one per conversation (one per
    scope for a ``card_scoped`` type, see :func:`subjects.resolve_cards`).

    A conversation with no subject is simply absent from the answer; that is
    not a degradation, it is a thread about nothing in particular.

    ``resolved`` is a ``{(type, key, scope_key): resolution}`` map a caller
    already has — the inbox search resolves cards to match titles, and asking
    the same provider for the same keys again in the same request would be a
    second round trip for an answer already in hand. Only the subjects it does
    not cover are fetched. ``viewer`` is who the cards are read for; every
    HTTP path passes the request's user. ``viewer=None`` (or an anonymous
    user) means no reader: a ``card_scoped`` type is then asked without
    ``viewer_id`` and its cards are narrowed by scope only, so a server-side
    caller without a viewer must not render them to a person.

    A card is what the subject is NOW, so a viewer cut off from a conversation
    gets none for it.
    """
    from .subjects import resolve_cards

    if viewer is not None and cutoff.kinds_in_force():
        conversations = [
            c for c in conversations
            if not any(
                p.user_id == viewer.pk and cutoff.cut_of(p, c) is not None
                for p in c.participants.all()
            )
        ]

    def subject(c):
        return (c.subject_type, c.subject_key, c.scope_key)

    wanted = {subject(c) for c in conversations if c.subject_type and c.subject_key}
    if not wanted:
        return {}
    known = dict(resolved or {})
    missing = wanted - set(known)
    if missing:
        known.update(resolve_cards(missing, viewer_id=_card_viewer_id(viewer)))
    return {
        str(c.id): known[subject(c)]
        for c in conversations
        if subject(c) in known
    }


# ── Moderation: hide, unhide, move ───────────────────────────────────────

#: ``Message.hide_source`` values.
HIDE_SOURCE_MODERATOR = "moderator"
HIDE_SOURCE_VERDICT = "verdict"

#: What a reason code looks like (stapel-moderation keeps 64 characters).
_REASON_CODE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")


def can_moderate(user, scope_key: str) -> bool:
    """Does ``user`` moderate messages in ``scope_key``? (scope provider)."""
    from .scope import get_scope_provider

    if user is None or not getattr(user, "is_authenticated", False):
        return False
    return bool(get_scope_provider().can_moderate(user, scope_key))


def may_read_hidden(message: Message, user) -> bool:
    """The author and the scope's moderators read a hidden message."""
    if user is None:
        return False
    if message.sender_id is not None and str(message.sender_id) == str(user.pk):
        return True
    return can_moderate(user, message.conversation.scope_key)


def _rejournal(
    message: Message, fields: list, emit, event: str, extra: dict,
    readers: cutoff.Readers = cutoff.EVERYBODY,
):
    """Save ``fields`` under a fresh ``rev_seq`` and emit ``event``. Called
    only inside its callers' ``mutate_and_emit()`` block (``emit`` is that
    block's), so the row and the outbox row commit together."""
    conv, rev = _allocate_seq(message.conversation_id, readers)
    message.rev_seq = rev
    message.save(update_fields=[*fields, "rev_seq"])
    emit(  # emit-check: ok — `emit` is the caller's mutate_and_emit() handle
        event,
        {
            "message_id": str(message.id),
            "conversation_id": str(conv.id),
            "conversation_kind": conv.kind,
            "scope_key": conv.scope_key,
            "sender_id": str(message.sender_id) if message.sender_id else None,
            "seq": message.seq,
            "rev_seq": message.rev_seq,
            **extra,
        },
        key=str(conv.pk),
    )
    _schedule_fanout(message, conv, readers)
    return conv


@cutoff.asks_again
def hide_message(
    *, message: Message, actor=None, reason: str = "",
    source: str = HIDE_SOURCE_MODERATOR, reason_code: str = "",
) -> Message:
    """Hide a message, keeping its content.

    The row keeps ``body`` and ``attachments``; ``hidden_at`` /
    ``hidden_by`` / ``hide_reason`` / ``hide_source`` are stamped and the
    row is re-journaled under a fresh ``rev_seq`` — so every open socket and
    every replay receives it in the tombstone shape (``hidden: true``, empty
    body, no attachments), the inbox line and search stop drawing it, and
    unread counts drop it. Over REST its author and the scope's moderators
    still read it whole. Idempotent: hiding a hidden message changes nothing.
    Authority is the caller's (the view asks :func:`can_moderate`; a
    verdict is its own authority). Emits ``chat.message.hidden``.

    ``reason`` is stored and never emitted: it is a moderator's own words.
    ``reason_code`` is a code from a closed list and goes out with the event;
    a value that is not shaped like one goes out as ``""``.
    """
    if not _REASON_CODE.fullmatch(reason_code or ""):
        reason_code = ""
    readers = cutoff.ask(message.conversation, actor)
    cutoff.refuse_writer(message.conversation, readers, actor)
    with mutate_and_emit() as emit:
        # The caller's instance may be stale (a verdict and a moderator can
        # race); decide on the row as it is under the lock.
        _lock_conversation(message.conversation_id)
        message = _lock_message(message.pk)
        if message.deleted_at is not None or message.hidden_at is not None:
            return message
        message.hidden_at = timezone.now()
        message.hidden_by = actor if source == HIDE_SOURCE_MODERATOR else None
        message.hide_reason = (reason or "").strip()[:500]
        message.hide_source = source
        extra = {
            "hidden_at": message.hidden_at.isoformat(),
            "actor_id": str(actor.pk) if actor is not None else None,
            "source": source,
            "reason_code": reason_code,
        }
        if _events_carry_content():
            extra["reason"] = message.hide_reason
        _rejournal(
            message,
            ["hidden_at", "hidden_by", "hide_reason", "hide_source"],
            emit,
            "chat.message.hidden",
            extra,
            readers,
        )
    return message


@cutoff.asks_again
def unhide_message(*, message: Message, actor=None, source: str = HIDE_SOURCE_MODERATOR) -> Message:
    """Lift a hide: the message is re-delivered whole under a fresh
    ``rev_seq``. Emits ``chat.message.unhidden``. A verdict lifts only what a
    verdict hid (``source="verdict"``); a moderator lifts either."""
    readers = cutoff.ask(message.conversation, actor)
    cutoff.refuse_writer(message.conversation, readers, actor)
    with mutate_and_emit() as emit:
        _lock_conversation(message.conversation_id)
        message = _lock_message(message.pk)
        if message.hidden_at is None:
            return message
        if source == HIDE_SOURCE_VERDICT and message.hide_source != HIDE_SOURCE_VERDICT:
            return message
        message.hidden_at = None
        message.hidden_by = None
        message.hide_reason = ""
        message.hide_source = ""
        message.hide_lifted_at = timezone.now()
        _rejournal(
            message,
            ["hidden_at", "hidden_by", "hide_reason", "hide_source", "hide_lifted_at"],
            emit,
            "chat.message.unhidden",
            {
                "actor_id": str(actor.pk) if actor is not None else None,
                "source": source,
            },
            readers,
        )
    return message


def move_message(*, message: Message, target: Conversation, actor) -> Message:
    """Move a message to another ROOM of the same scope. Returns the copy.

    A thread's order is its ``seq``, allocated at send, so a message cannot
    be re-parented into another thread's order: the move appends a COPY to
    ``target`` — same sender, body, attachments and original ``created_at``,
    ``moved_from`` pointing back — and turns the original into a tombstone
    with ``moved_to`` pointing at the copy, re-journaled so open clients
    drop it. Deliberate choices:

    - ``reply_to`` is not carried (the quoted message is in another
      thread); replies TO the original keep pointing at its tombstone.
    - the attachments' CDN claims move with them: claimed for the copy,
      then released for the original, both after commit.
    - no notification is sent and the copy is not idempotency-keyed.

    Refused (:class:`MoveRefused`): another scope, a non-room on either
    side, the same room, a system line, a tombstone, a hidden message, a
    closed target. An ``actor`` must also be able to post in ``target``
    under its access policy (:func:`require_can_post`: ``NotScopeMember`` /
    ``WriteForbidden`` / ``AccessUnavailable``) — a move is a write there.
    Emits ``chat.message`` for the copy and ``chat.message.moved`` for the
    original.
    """
    source = message.conversation
    if (
        not is_room(source) or not is_room(target)
        or source.scope_key != target.scope_key
        or source.pk == target.pk
        or message.kind != MessageKind.TEXT
        or message.deleted_at is not None
        or message.hidden_at is not None
        or target.state == RoomState.CLOSED
    ):
        raise MoveRefused()
    if actor is not None:
        require_can_post(target, actor)
    with mutate_and_emit() as emit:
        for pk in sorted((source.pk, target.pk), key=str):
            _lock_conversation(pk)
        message = _lock_message(message.pk)
        if message.deleted_at is not None or message.hidden_at is not None:
            raise MoveRefused()
        # Rooms only: nobody is cut off from one.
        tconv, tseq = _allocate_seq(target.pk, cutoff.EVERYBODY)
        if tconv.state == RoomState.CLOSED:
            raise MoveRefused()
        copy = Message.objects.create(
            conversation=tconv,
            sender_id=message.sender_id,
            seq=tseq,
            rev_seq=tseq,
            kind=message.kind,
            body=message.body,
            attachments=list(message.attachments or []),
            moved_from=message,
        )
        Message.objects.filter(pk=copy.pk).update(
            created_at=message.created_at, edited_at=message.edited_at
        )
        copy.created_at, copy.edited_at = message.created_at, message.edited_at
        # ``mention_ids`` is null, not []: they are not stored, so not known.
        payload = _message_payload(copy, tconv)
        payload.update(mention_ids=None, reply_to_sender_id=None, push_candidate_ids=[])
        emit("chat.message", payload, key=str(tconv.pk))
        _schedule_fanout(copy, tconv, cutoff.EVERYBODY)
        # The claim follows the media: the copy's create claims before the
        # tombstone below releases (on-commit order), so the sweeper never
        # sees it unclaimed in between.

        message.body = ""
        message.attachments = []
        message.deleted_at = timezone.now()
        message.moved_to = copy
        _rejournal(
            message,
            ["body", "attachments", "deleted_at", "moved_to"],
            emit,
            "chat.message.moved",
            {
                "moved_to": str(copy.id),
                "target_conversation_id": str(tconv.id),
                "actor_id": str(actor.pk) if actor is not None else None,
                "moved_at": message.deleted_at.isoformat(),
            },
        )
    return copy

