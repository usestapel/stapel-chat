"""Models for stapel-chat.

The generic messaging core: ``Conversation`` (a thread — direct, group or
support), ``ConversationParticipant`` (membership + role + read marker) and
``Message`` (a monotonic per-conversation ``seq``, text or system body,
optional reply and opaque attachment keys).

House rules (docs/library-standard.md §3.8):
- the user model is only ``settings.AUTH_USER_MODEL``;
- **no FK to Organization/Workspace/CDN** — scoping is the opaque
  ``scope_key`` string (resolved via the SCOPE_PROVIDER seam) and file storage
  is the host's concern (a message carries only opaque attachment *keys*, never
  bytes);
- cross-service handles are UUIDs (``Conversation.id`` / ``Message.id``) so the
  ``chat.message`` emit carries stable ids the host can pin to.

Ordering is by ``Message.seq`` — a strictly monotonic counter allocated
per-conversation from ``Conversation.last_seq`` under a row lock. seq (not a
timestamp) is the canonical anchor for history pagination and the resume cursor
for realtime replay: it is total, strictly increasing and never collides (the
``(conversation, seq)`` unique constraint is the backstop).
"""
import uuid

from django.conf import settings
from django.db import models
from stapel_core.django.cdn import CdnClaim, CdnRefListField


class ConversationKind(models.TextChoices):
    """The three flavors of thread, all backed by this one model.

    Members:
        DIRECT: A 1:1 thread, idempotent by its (scope, participant-pair) —
            a second create for the same pair returns the existing thread.
        GROUP: A many-party thread (no idempotency; each create is a new one).
        SUPPORT: A customer↔operator thread with a queue/assignment lifecycle
            (see ``SupportStatus`` and the support service layer).
    """

    DIRECT = "direct", "Direct"
    GROUP = "group", "Group"
    SUPPORT = "support", "Support"


class SupportStatus(models.TextChoices):
    """Lifecycle of a ``support`` conversation (blank for the other kinds).

    Members:
        OPEN: Awaiting or receiving attention (the queue state before assign,
            and the working state after — assignment does not change status,
            it sets the operator).
        PENDING: Parked waiting on the customer (operator's ball is not in
            their court).
        RESOLVED: Closed out. ``reopen`` flips it back to OPEN.
    """

    OPEN = "open", "Open"
    PENDING = "pending", "Pending"
    RESOLVED = "resolved", "Resolved"


class ParticipantRole(models.TextChoices):
    """A participant's role in a conversation.

    Members:
        MEMBER: An ordinary participant (both sides of a direct/group thread,
            and the customer in a support thread).
        OPERATOR: A support agent. Assigning a support conversation adds the
            agent as an ``operator`` participant.
    """

    MEMBER = "member", "Member"
    OPERATOR = "operator", "Operator"


class Membership(models.TextChoices):
    """Who may read and write a conversation.

    Members:
        EXPLICIT: The participant rows are the membership (every direct and
            support thread, and a group created with a participant list).
        SCOPE: A ROOM — every account the scope provider answers "member of
            this scope" for may read and post. Participant rows are created
            lazily on first contact and carry only the per-person markers
            (read, delivered, left, cleared); they never grant access on their
            own, so a person who leaves the scope loses the room at once.
    """

    EXPLICIT = "explicit", "Explicit"
    SCOPE = "scope", "Scope"


class RoomState(models.TextChoices):
    """Whether a ROOM takes new messages.

    Members:
        OPEN: Readers post as their access allows (every room before 0.15).
        CLOSED: Read-only for everyone, managers included: no send, edit or
            delete from any door. History stays; system lines still land.
    """

    OPEN = "open", "Open"
    CLOSED = "closed", "Closed"


class MessageKind(models.TextChoices):
    """A message's kind.

    Members:
        TEXT: An ordinary authored message (has a ``sender``).
        SYSTEM: A system/event line (assignment, resolve, …). ``sender`` is
            null; the body is a machine/i18n-friendly marker the host renders.
    """

    TEXT = "text", "Text"
    SYSTEM = "system", "System"


class ReplyState(models.TextChoices):
    """What a quoted message is now, as a reply's ``reply_preview`` says.

    Derived from the original's own columns at read time, never stored.

    Members:
        LIVE: Readable; the preview carries its text and attachment marks.
        DELETED: A tombstone (deleted by its author or erased).
        HIDDEN: Hidden by moderation, for every reader of the preview.
        MOVED: Moved to another room by a moderator (a tombstone whose
            ``moved_to`` names the copy).
    """

    LIVE = "live", "Live"
    DELETED = "deleted", "Deleted"
    HIDDEN = "hidden", "Hidden"
    MOVED = "moved", "Moved"


def _room_key(scope_key: str, subject_type: str, subject_key: str) -> str:
    """Dedup key of the ONE scope room about a subject in a scope."""
    return f"{scope_key}\x1f{subject_type}\x1f{subject_key}"


def _direct_key(
    scope_key: str,
    user_a,
    user_b,
    subject_type: str = "",
    subject_key: str = "",
) -> str:
    """Canonical dedup key for a direct thread: order-independent over the
    participant pair, namespaced by scope **and by the thread's subject**.

    Through 0.5.x this hashed the pair alone, so one buyer and one seller
    could hold exactly ONE thread no matter how many things they discussed —
    and every consumer that needed "a conversation about *that*" had to keep
    its own many-subjects-per-thread table to avoid rendering the wrong
    header. The subject is part of a direct thread's identity now.

    **The subject-less key is byte-identical to the old one.** The subject
    segments are appended only when there is a subject, which is what lets
    every conversation that already exists keep its identity and keep being
    found by an unchanged ``create_direct`` call. No data migration, and no
    silent duplicate of a live thread. See the 0.6.0 CHANGELOG entry for what
    that means for a pair who already had a thread before their first
    subject.
    """
    a, b = sorted((str(user_a), str(user_b)))
    key = f"{scope_key}\x1f{a}\x1f{b}"
    if subject_type or subject_key:
        key = f"{key}\x1f{subject_type}\x1f{subject_key}"
    return key


class Conversation(models.Model):
    """A thread of messages between participants.

    ``last_seq`` is the high-water mark of message ``seq`` in this thread; the
    send path locks the row, allocates ``last_seq + 1`` and stores it, so seq
    is strictly monotonic even under concurrent sends (not gapless: edits and
    deletes take their ``rev_seq`` from the same counter).

    ``direct_key`` is set only for ``direct`` threads (the order-independent
    participant-pair-**and-subject** key) and is uniquely constrained *among
    direct threads*, which is what makes direct creation idempotent. It is
    blank for group and support threads (which are never deduplicated).

    ``subject_type`` / ``subject_key`` say what the thread is ABOUT, as an
    opaque pair this module never parses (moderation's ``(target_type,
    target_key)`` idiom). Blank means "about nothing in particular", which is
    every thread a generic chat opens. The type must be registered
    (:mod:`stapel_chat.subjects`) at creation time, and its policy names the
    comm Function that turns the key into a renderable card.

    ``support_status`` is meaningful only for ``support`` threads (blank
    otherwise). ``assigned_operator`` is the currently assigned agent (null =
    unassigned, i.e. still in the queue).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=16, choices=ConversationKind.choices)
    # Opaque host-supplied scope (workspace_id / org_id / tenant / ""). The
    # library never interprets it; the SCOPE_PROVIDER seam resolves & filters.
    scope_key = models.CharField(max_length=255, blank=True, default="", db_index=True)

    # Idempotency key for direct threads only (blank elsewhere). See
    # _direct_key. Widened from 600 in 0.6.0 to hold the subject segments:
    # scope (255) + two uuids + type (32) + key (255) + separators.
    direct_key = models.CharField(max_length=900, blank=True, default="")

    # What this thread is about — an opaque pair, never parsed here. Blank on
    # a thread about nothing in particular, which is every thread a generic
    # chat opens. See stapel_chat.subjects.
    subject_type = models.CharField(max_length=32, blank=True, default="")
    subject_key = models.CharField(max_length=255, blank=True, default="")

    # Who may read and write: the participant rows, or the whole scope (a
    # room). See Membership.
    membership = models.CharField(
        max_length=16, choices=Membership.choices, default=Membership.EXPLICIT
    )
    # Optional display title (a room's topic). Blank on a thread whose header
    # is its counterpart or its subject card.
    title = models.CharField(max_length=200, blank=True, default="")
    # Idempotency key of a subject room (scope + subject), blank elsewhere.
    room_key = models.CharField(max_length=600, blank=True, default="")
    # A room's topic card (0.15): what it is for, whether it takes messages,
    # whether it is off the default list, and whether a list pins it first.
    # Changed only through services.update_room, which emits and announces.
    description = models.TextField(blank=True, default="")
    state = models.CharField(
        max_length=16, choices=RoomState.choices, default=RoomState.OPEN
    )
    hidden_at = models.DateTimeField(null=True, blank=True, default=None)
    pinned = models.BooleanField(default=False)

    # Who created an explicit group. With the workspace boundary on, a
    # participant belongs while they share an active workspace with the owner
    # (stapel_chat.cutoff). Null on a group, or somebody with no row in it =
    # derived when it is needed (cutoff.derive_owner). Means nothing while the
    # boundary is off, and nothing on another kind. No database constraint: code
    # that does not know the column can delete the user, and adding it takes no
    # lock on the users table. Read `owner_id`; `owner` may name nobody.
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="owned_conversations",
        db_constraint=False,
        db_index=False,
    )
    # True = the library chose the owner; an operator has not confirmed it
    # (services.transfer_group_ownership does).
    owner_derived = models.BooleanField(null=True, default=None, editable=False)

    # High-water mark of Message.seq in this thread (see class docstring).
    last_seq = models.PositiveBigIntegerField(default=0)

    # Support lifecycle (blank for direct/group).
    support_status = models.CharField(
        max_length=16, choices=SupportStatus.choices, blank=True, default=""
    )
    assigned_operator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="assigned_conversations",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]
        indexes = [
            models.Index(fields=["scope_key", "kind"], name="chat_conv_scope_kind"),
            models.Index(
                fields=["kind", "support_status"], name="chat_conv_support_queue"
            ),
            # "every conversation about that listing" — the read a consumer
            # makes when the subject itself changes (sold, withdrawn).
            models.Index(
                fields=["subject_type", "subject_key"], name="chat_conv_subject"
            ),
            models.Index(
                fields=["scope_key", "membership"], name="chat_conv_scope_rooms"
            ),
            # Built without blocking writers (migration 0015). Deleting a user
            # looks up the groups they own.
            models.Index(fields=["owner"], name="chat_conv_owner"),
        ]
        constraints = [
            # At most one direct thread per (scope, participant-pair). Partial
            # so group/support threads (direct_key="") never collide.
            models.UniqueConstraint(
                fields=["direct_key"],
                condition=models.Q(kind="direct"),
                name="chat_conv_uniq_direct",
            ),
            # At most one scope room per (scope, subject).
            models.UniqueConstraint(
                fields=["room_key"],
                condition=models.Q(membership="scope") & ~models.Q(room_key=""),
                name="chat_conv_uniq_room",
            ),
        ]

    def __str__(self):
        return f"{self.kind} {self.id}"


class ConversationParticipant(models.Model):
    """Membership of a user in a conversation, with role and read marker.

    ``last_read_seq`` is the seq of the newest message this participant has
    read; unread for them is ``count(Message.seq > last_read_seq authored by
    someone else)``.

    ``last_delivered_seq`` is the newest message their *client* acknowledged
    receiving. Delivered and read are two different facts — a phone with the
    app in the background has the message, and nobody has looked at it — and a
    UI that draws one tick and two ticks needs both. Both are readable over
    REST, which is what lets the live receipt travel as an ephemeral Signal
    instead of a durable event. What REST shows is not guaranteed to be
    monotonic (a block, a repaired marker, an erased last message): clients
    MUST keep the highest value they have seen.

    ``left_at`` is when this participant LEFT the thread, and ``null`` for
    everyone who is still in it. Leaving **hides** — the row stays, the
    messages stay, and the other participants keep the whole conversation.
    The row has to stay: it carries the read markers, it is what a direct
    thread's uniqueness is built on, and deleting it would take the history
    away from somebody who only asked for the thread to leave their inbox.
    A message somebody *writes* clears the marker again for everyone in the
    thread (:func:`stapel_chat.services.leave_conversation` states the whole
    rule) — a thread being written in is a live thread.

    ``cleared_at`` is where this participant's history starts for them, and
    ``null`` for everyone who has never cleared it. It is the standard
    messenger "clear history **for me**": every message created at or before
    the mark stops being listed, counted, previewed and searched **for this
    participant only** — no row is touched, no message is deleted, and the
    other side's thread is not changed in any way. Clearing again moves the
    mark forward; messages written after it show normally, because the mark
    is a floor on ``Message.created_at`` and never a state on a message.
    :func:`stapel_chat.services.clear_conversation` states the whole rule.

    Why ``created_at`` and not ``seq``: ``seq`` doubles as the revision
    journal (:class:`Message`), so a mark stored as a seq would be crossed by
    the next edit of an *older* message and let it back into a cleared
    thread. The instant a message was written never moves.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name="participants"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="chat_participations",
    )
    role = models.CharField(
        max_length=16, choices=ParticipantRole.choices, default=ParticipantRole.MEMBER
    )
    last_read_seq = models.PositiveBigIntegerField(default=0)
    last_delivered_seq = models.PositiveBigIntegerField(default=0)
    # Null = still in the thread. See the class docstring: this hides, it
    # does not remove. No index of its own — every read of it is already
    # narrowed to one user's participations by `chat_participant_user`, and
    # a second index on a column that is null for almost every row would be
    # paid for by every send.
    left_at = models.DateTimeField(null=True, blank=True, default=None)
    # Null = this participant has never cleared their history. See the class
    # docstring: this hides, for one person, and deletes nothing. No index of
    # its own, for the reason `left_at` has none — every read of it is already
    # narrowed to one user's participations by `chat_participant_user`.
    cleared_at = models.DateTimeField(null=True, blank=True, default=None)
    # Null = served everything. Otherwise the journal position this participant
    # was last served up to when they fell outside the workspace boundary: a
    # ceiling on Message.rev_seq, so neither a later message nor a later change
    # to an old one reaches them. Written and lifted by stapel_chat.cutoff.
    # Not a Positive field: its CHECK would scan the table when it is added.
    cut_seq = models.BigIntegerField(null=True, blank=True, default=None)
    # True = the mark was set with no answer about this person (an outage, a row
    # saved by hand). It bounds reads like any other; the first answer removes
    # it or makes it a confirmed one at the same position, and until then they
    # may still come to own the group (cutoff.derive_owner). False = confirmed.
    # Null beside a mark = confirmed under an earlier owner: no answer lifts it,
    # an operator does (services.readmit_participant).
    cut_provisional = models.BooleanField(null=True, default=None, editable=False)
    # The workspace this participant was last confirmed to share with the group's
    # owner: asked first next time, and what is still known about them once that
    # owner is gone. Never an answer by itself.
    via_workspace = models.CharField(
        max_length=64, null=True, blank=True, default=None, editable=False
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "user"], name="chat_participant_uniq"
            ),
        ]
        indexes = [
            models.Index(fields=["user"], name="chat_participant_user"),
        ]

    def __str__(self):
        return f"{self.user_id} @ {self.conversation_id} ({self.role})"


class UserPresence(models.Model):
    """Whether a user is connected right now, and when they last were.

    Keyed by the user, because that is the natural key — presence is one fact
    per person, not a handle anybody cites across services. See
    :mod:`stapel_chat.presence` for why online is the AND of a connection
    count and a lease, and why a wrong answer degrades to "offline".

    ``connections`` is the number of sockets this deployment believes are open
    for the user (every chat socket, thread and inbox alike, counts). It is
    incremented on connect and floored-decremented on disconnect, so the last
    tab closing is visible to the peer at once.

    ``online_until`` is the lease the live socket keeps renewing. It exists
    for the case the counter cannot cover: a worker killed mid-socket never
    runs its disconnect, and without an expiry that user is online forever.

    ``last_seen_at`` is what the peer's header renders when the answer is
    offline. It moves on connect, on disconnect and on activity, throttled to
    one write per ``PRESENCE_WRITE_THROTTLE_S`` — a heartbeat is evidence of
    life, not a reason to write to the database every twenty seconds.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        primary_key=True,
        on_delete=models.CASCADE,
        related_name="chat_presence",
    )
    connections = models.IntegerField(default=0)
    online_until = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["online_until"], name="chat_presence_lease"),
        ]

    def __str__(self):
        return f"presence {self.user_id} ({self.connections} conn)"


class Message(models.Model):
    """A message in a conversation.

    ``seq`` is the per-conversation monotonic order key (see
    :class:`Conversation`). ``sender`` is null for ``system`` messages.
    ``reply_to`` quotes an earlier message (nulled if that message is later
    erased). ``attachments`` is a list of render descriptors, each carrying an
    opaque CDN ``key`` plus the metadata a bubble needs to paint without a
    second round trip — the module stores descriptors only, never bytes (see
    :mod:`stapel_chat.attachments`).

    Two sequences, and confusing them is the bug this docstring exists to
    prevent:

    * ``seq`` — the message's **position in the thread**. Allocated once, at
      creation, and never touched again. History pagination anchors on it and
      a client sorts by it.
    * ``rev_seq`` — the message's position in the conversation's **journal of
      revisions**. It starts equal to ``seq`` and is re-allocated (to a fresh
      ``last_seq + 1``) every time the row changes: an edit, a delete. It is
      the resume cursor: a socket replaying ``rev_seq > last_seq`` receives
      every message whose *content* the client has not seen, including one
      posted long ago and edited a minute back. Without it, an edit made while
      a client was offline would be invisible forever — the row would carry a
      seq the client had already acknowledged.

    A client therefore **upserts by ``id``, orders by ``seq``**, and treats the
    frame's own sequence purely as a cursor.

    **Deletion is a tombstone, never a removal.** ``deleted_at`` is stamped,
    ``body`` is emptied and ``attachments`` is cleared, and the row keeps being
    delivered — with a fresh ``rev_seq`` — precisely so that every client cache
    and offline database learns which id to purge. A row that simply vanished
    would leave the copy on the client forever, which is the opposite of what
    a delete is for. Retention: **permanent**. See MODULE.md for why there is
    no TTL.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name="messages"
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="chat_messages",
    )
    seq = models.PositiveBigIntegerField()
    # Journal position of the newest revision of this row (== seq until the
    # first edit/delete). The resume cursor — see the class docstring.
    rev_seq = models.PositiveBigIntegerField(default=0, db_index=True)
    kind = models.CharField(
        max_length=16, choices=MessageKind.choices, default=MessageKind.TEXT
    )
    body = models.TextField(blank=True, default="")
    reply_to = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="replies",
    )
    # Render descriptors: [{key, type, mime, bytes, aspect, preview_b64, ...}].
    # Files live in the host CDN; this module never sees bytes. The `key` of
    # every descriptor (and a legacy bare-string item) is claimed with the CDN
    # by construction — see `cdn_claim` below.
    attachments = CdnRefListField(item_key="key", blank=True)

    # Sender-generated idempotency key. A send retried over a socket that
    # dropped mid-flight must not post the message twice — the client keeps
    # the same id and the second attempt returns the first row. It also lets
    # the sender reconcile its optimistic bubble with the frame that comes
    # back, which is what makes Enter-to-send feel instant without any
    # server-side draft concept.
    client_msg_id = models.CharField(max_length=64, blank=True, default="")

    # Presence is the flag. `edited_at` null == never edited; `deleted_at`
    # null == live. Two timestamps rather than two booleans + two timestamps:
    # a boolean that can disagree with its timestamp is a bug waiting.
    edited_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    # Moderation (0.15). A hidden message keeps its body: the author and the
    # scope's moderators still read it over REST, everyone else — and every
    # shared surface (socket frames, replay, inbox line, search, events) —
    # gets the tombstone shape. See services.hide_message.
    hidden_at = models.DateTimeField(null=True, blank=True, default=None)
    hidden_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    hide_reason = models.CharField(max_length=500, blank=True, default="")
    # "moderator" (a person, REST) or "verdict" (a stapel-moderation case):
    # an approving verdict lifts only what a verdict hid.
    hide_source = models.CharField(max_length=16, blank=True, default="")
    # When a hide was last lifted. A verdict decided before it is a
    # redelivery of a decision somebody already overrode, not a new one.
    hide_lifted_at = models.DateTimeField(null=True, blank=True, default=None)
    # A message moved to another room leaves a tombstone here pointing at its
    # copy there (services.move_message); the copy points back.
    moved_to = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    moved_from = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    created_at = models.DateTimeField(auto_now_add=True)

    # The claim key `chat/message/<uuid>` is frozen: fleets already hold claims
    # under it (written by the hand-rolled sync before 0.18.0; a test pins it).
    # A tombstone (delete, erasure, move) claims nothing.
    cdn_claim = CdnClaim(
        service="chat", entity_type="message",
        live=lambda message: message.deleted_at is None,
        watch=("deleted_at",),
        proof="tests/test_cdn_claims.py::test_a_photo_sent_in_a_message_survives_the_sweep",
    )

    class Meta:
        ordering = ["conversation", "seq"]
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "seq"], name="chat_message_uniq_seq"
            ),
            # Idempotent send, per SENDER: a client-chosen key ("tmp-1", a
            # counter) is only unique within one author's sends, so a
            # per-conversation key let one participant's retry swallow another
            # participant's message. Partial so the blank default never
            # collides. A sender detached by erasure is NULL, and NULLs never
            # collide, so erasure cannot trip it.
            models.UniqueConstraint(
                fields=["conversation", "sender", "client_msg_id"],
                condition=~models.Q(client_msg_id="") & ~models.Q(kind="system"),
                name="chat_message_uniq_sender_client_id",
            ),
            # System lines have no sender; their key is per conversation.
            models.UniqueConstraint(
                fields=["conversation", "client_msg_id"],
                condition=~models.Q(client_msg_id="") & models.Q(kind="system"),
                name="chat_message_uniq_system_client_id",
            ),
        ]
        indexes = [
            models.Index(fields=["conversation", "seq"], name="chat_message_conv_seq"),
            # The replay query: rev_seq > cursor within one conversation.
            models.Index(
                fields=["conversation", "rev_seq"], name="chat_message_conv_rev"
            ),
        ]

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    @property
    def is_edited(self) -> bool:
        return self.edited_at is not None

    def __str__(self):
        state = " [deleted]" if self.deleted_at else ""
        return f"{self.conversation_id}#{self.seq} ({self.kind}){state}"
