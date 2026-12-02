"""Dataclass DTOs — the API models of stapel-chat (never ORM instances)."""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional


@dataclass
class ParticipantResponse:
    """A conversation participant.

    Attributes:
        user_id: The participant's user id.
        role: ``member`` or ``operator``.
        last_read_seq: seq of the newest message this participant has read.
        last_delivered_seq: seq of the newest message their client
            acknowledged receiving. Delivered is a weaker fact than read; a
            UI that draws one tick and two ticks needs both.
        online: Whether THIS participant is connected right now — a
            server-side fact derived from their own sockets
            (:mod:`stapel_chat.presence`), never from the reader's. A client
            that renders "online" from its own socket state is stating that
            its own network is up and labelling it with somebody else's name;
            that is the bug this field exists to delete.
        last_seen_at: When they were last connected or active. What a header
            renders when ``online`` is false ("last seen 5 minutes ago").
            ``null`` means this deployment has never seen them connect —
            distinct from "seen long ago", so a UI can say nothing rather
            than invent a date.
        online_until: When this ``online`` stops being believable — the lease
            deadline (:mod:`stapel_chat.presence`). **A reader must stop
            treating ``online`` as true at this instant**, exactly as the
            server does. It is here because a lease running out is a SILENT
            transition: a flip is announced from a disconnect, and a socket
            that dies without one (a killed tab, a lost worker) produces no
            event at all — the server heals on its own clock, and a client
            that cannot see the deadline never learns. ``null`` when this
            deployment has never seen them connect.
        left_at: When this participant LEFT the thread, or ``null`` while
            they are still in it. The durable half of the
            ``chat.participant.left`` system line — the same discipline the
            read markers follow, so a client that was not there when the line
            was posted reads the state instead of replaying history. Leaving
            hides the thread for the leaver and takes nothing away from
            anybody else, and the marker clears again the moment anyone
            writes (:func:`stapel_chat.services.leave_conversation`), so a UI
            renders it as "left", never as "removed".
    """

    user_id: str
    role: str
    last_read_seq: int
    last_delivered_seq: int = 0
    online: bool = False
    last_seen_at: Optional[datetime] = None
    online_until: Optional[datetime] = None
    left_at: Optional[datetime] = None


@dataclass
class AttachmentResponse:
    """One attachment, carrying everything a bubble needs to paint on first
    frame — no second round trip, and no reflow when the asset lands.

    Every field is present on every attachment, ``null`` where it does not
    apply or the CDN has not produced it yet; which of them a given ``type``
    is expected to populate is declared by the attachment-type registry
    (:mod:`stapel_chat.attachments`), which is open — a sticker is a settings
    line, not a release.

    The names are **stapel-cdn's** (`cdn.describe`), because they name the
    same things and two vocabularies for one thing is how a seam rots.

    Attributes:
        key: Opaque CDN ref (``<type>/<hash>``). The only field this module
            stores by itself; the bytes are never here.
        type: Registry type, and the CDN's media ``kind``: ``image`` / ``gif``
            / ``video`` / ``audio`` / ``file`` out of the box, plus whatever
            the host registered in both.
        mime: Content type.
        bytes: Byte size of the original.
        name: Original filename (documents).
        ext: Lowercase extension (documents).
        width: Pixel width (image/gif/video).
        height: Pixel height (image/gif/video).
        aspect: ``width / height`` — the number that reserves the box before
            the image arrives, which is what stops the list jumping.
        square: Whether the asset is square within a pixel.
        animated: Whether it moves, so a UI offers a play affordance rather
            than treating it as a still.
        duration_ms: Playback length (audio/video). ``null`` means
            **unmeasured**, never zero — a zero-length voice message and an
            unmeasured one are different facts.
        preview_b64: The inline placeholder as a ``data:image/webp;base64,…``
            URI, bounded by the CDN's byte budget.
        preview_kind: What ``preview_b64`` depicts — ``blur`` (a 16px LQIP),
            ``poster`` (a video frame), ``waveform`` (a voice amplitude
            strip), or ``null`` (a document: nothing but an icon). It is a
            **separate field on purpose**: it follows from ``type``, so it is
            known before any preview exists and a client can reserve the
            right-shaped placeholder immediately.
        poster_url: A video's full poster image, present only once the poster
            actually exists — never derived from the hash.
        meta_status: ``ok`` / ``partial`` / ``missing``.
        meta_reason: Why, whenever the status is not ``ok``
            (``ffmpeg_missing``, ``not_generated``, ``preview_over_budget``,
            ``unknown_ref``, …). A degraded attachment stays renderable: this
            is what lets a client tell "still generating" from "this
            deployment has no ffmpeg" and draw the right placeholder.
        variants: Per-tier CDN geometry ``[{tier, branch, url, width,
            height}]`` for a responsive ``srcset``. Resolved for each read and
            never stored: a private object's URL is a signed link that
            expires (stapel-cdn ``SIGNED_MEDIA_TTL_SECONDS``).
        href: This module's stable link to the attachment
            (``…/messages/<id>/attachments/<index>``). It does not expire:
            every request re-checks the caller's access and redirects to a
            freshly resolved URL. For anything kept past a page view — a
            download link, an e-mail, a push notification. ``null`` for a
            non-media type or when no CDN metadata is configured.
    """

    key: str
    type: str
    mime: Optional[str] = None
    bytes: Optional[int] = None
    name: Optional[str] = None
    ext: Optional[str] = None
    width: Optional[int] = None
    height: Optional[int] = None
    aspect: Optional[float] = None
    square: Optional[bool] = None
    animated: Optional[bool] = None
    duration_ms: Optional[int] = None
    preview_b64: Optional[str] = None
    preview_kind: Optional[str] = None
    poster_url: Optional[str] = None
    meta_status: str = "missing"
    meta_reason: Optional[str] = None
    variants: List[Dict[str, Any]] = field(default_factory=list)
    href: Optional[str] = None


@dataclass
class MessageResponse:
    """A single message — or its tombstone.

    A deleted message is still returned: same ``id``, same ``seq``, empty
    ``body``, empty ``attachments``, ``deleted=true``. That is deliberate, and
    it is what a client cache needs — an id that stops arriving is an id
    nobody can purge.

    Attributes:
        id: Message id (UUID).
        conversation_id: Owning conversation id.
        sender_id: Author's user id (null for system messages).
        seq: Position in the thread. Immutable — sort by this.
        rev_seq: Position in the conversation's revision journal; changes on
            every edit/delete. The realtime resume cursor, never a sort key.
        kind: ``text`` or ``system``.
        body: Message text (empty when only attachments are present, and
            always empty on a tombstone).
        reply_to: Quoted message id, if any.
        attachments: Render descriptors (see :class:`AttachmentResponse`).
        client_msg_id: The sender's own idempotency key, echoed back so an
            optimistic bubble can be reconciled with the real row.
        edited: Whether the body was changed after posting.
        edited_at: When it was changed (null if never).
        deleted: Whether this is a tombstone.
        deleted_at: When it was deleted (null if live).
        hidden: Hidden by moderation. Its author and the scope's moderators
            still get ``body`` and ``attachments``; everyone else gets them
            empty (the tombstone shape, ``deleted`` stays false).
        hidden_at: When it was hidden (null if not).
        hidden_by: The moderator who hid it — moderators only, else empty
            (empty too when a verdict hid it).
        hide_reason: Why — moderators only, else blank.
        moved_to: On the tombstone a moved message leaves: its copy's id.
        moved_from: On the copy: the original's id.
        created_at: Creation time (tz-aware ISO 8601).
    """

    id: str
    conversation_id: str
    seq: int
    rev_seq: int
    kind: str
    body: str
    created_at: datetime
    sender_id: Optional[str] = None
    reply_to: Optional[str] = None
    attachments: List[AttachmentResponse] = field(default_factory=list)
    client_msg_id: Optional[str] = None
    edited: bool = False
    edited_at: Optional[datetime] = None
    deleted: bool = False
    deleted_at: Optional[datetime] = None
    hidden: bool = False
    hidden_at: Optional[datetime] = None
    hidden_by: str = ""
    hide_reason: str = ""
    moved_to: Optional[str] = None
    moved_from: Optional[str] = None


@dataclass
class SubjectResponse:
    """What a conversation is about, and the card somebody else rendered.

    The ``(type, key)`` pair is this module's; the ``card`` is not — it is
    whatever the subject type's ``card_function`` answered, passed through
    untouched. Chat does not know what a listing is and never will, so it
    stores a name and asks the owner.

    Attributes:
        type: Registered subject type (``listing``, …).
        key: Opaque key within that type.
        card: The provider's card, or ``null`` when there is none to show.
            Its shape belongs to the provider — a deleted subject typically
            answers a ``gone`` card rather than nothing, so ``null`` here
            means the card could not be obtained, not that the subject is
            gone.
        meta_status: ``ok`` / ``partial`` / ``missing`` — the attachment
            vocabulary, for the same reason: a degraded header stays
            renderable and says why.
        meta_reason: ``subject_type_unregistered`` /
            ``card_function_unreachable`` / ``card_function_failed`` /
            ``card_missing``, or null when the status is ``ok``. A header that
            could not be built says WHY rather than looking like a thread
            about nothing.
    """

    type: str
    key: str
    card: Optional[Dict[str, Any]] = None
    meta_status: str = "ok"
    meta_reason: Optional[str] = None


@dataclass
class LastMessageResponse:
    """The one line an inbox row draws under the title.

    A projection, not a message: enough to PAINT the row, and deliberately not
    enough to stand in for the thread (no id, no attachment DESCRIPTORS — only
    their types and how many — no revision cursor; a client that wants those
    opens the conversation). It is annotated
    for a whole page in the same query the list already costs, because the
    alternative a client is otherwise driven to — ``GET /messages?limit=1`` per
    row — is fifty requests for a fifty-row inbox.

    Attributes:
        seq: That message's position in the thread — the newest one in it.
            Carried so a client can tell whether the line it holds is still
            the row's current one. (It is NOT always equal to the
            conversation's ``last_seq``: that counter is shared with the
            revision journal and runs ahead of every ``seq`` as soon as
            anything in the thread is edited or deleted.)
        kind: ``text`` or ``system``.
        sender_id: Author's user id, or null for a system line.
        created_at: When it was posted — what the row timestamps.
        body_preview: The text the row DRAWS for that line, or ``null``.
            Plain, single-line, at most 140 characters. Null in exactly three
            cases — the same three the conversation-list search excludes, from
            the same rule (``services.drawn_last_line``): a TOMBSTONE (the row
            draws "deleted", never the body that was withdrawn), a message
            with no body at all (attachment-only), and a SYSTEM line whose
            marker this deployment gave no words
            (``STAPEL_CHAT['SYSTEM_LINE_LABELS']``) — a marker like
            ``video.call.ended:188`` is machine vocabulary, and printing it at
            a reader is worse than printing nothing. ``kind`` says which case
            it is, so a client renders its own phrase rather than guessing.
            ``last_message`` itself is null only for a thread with no messages.
        preview_reason: Which of the ``null`` cases this is, or
            ``null`` when ``body_preview`` has words. ``"deleted"`` for a
            tombstone, ``"attachment"`` for a body-less message that carries
            attachments, ``"system"`` for a system marker with no label,
            ``"hidden"`` for a message hidden by moderation (0.15). A
            client that wants to say "Message deleted" rather than the
            "Attachment" it defaults to (right for the common case, wrong —
            and never "deleted" — for the other) reads this instead of
            guessing from ``kind`` alone. Decided once, in
            ``services.last_line_reason``, over the same columns
            ``body_preview`` is built from.
        attachment_types: The DISTINCT attachment types the last message
            carries, **in order of appearance** — ``image`` / ``gif`` /
            ``video`` / ``audio`` / ``file``, or any type this deployment
            registered. Empty for a message with no attachments and for a
            tombstone. ``preview_reason: "attachment"`` says the line is a
            file rather than words and not WHICH, so a row drew one generic
            clip for a photo, a voice note and a PDF alike; this is what lets
            it draw the picture mark for a picture. The registry is OPEN
            (:mod:`stapel_chat.attachments`), so this is **not an enum**: a
            client maps the names it knows and falls back to its generic mark
            for the rest rather than switching exhaustively. Order of
            appearance, not sorted — the first icon is the attachment the
            bubble leads with.
        attachment_count: How many attachments that message carries — the
            total, not the number of distinct types, because a ``+N`` drawn
            next to two icons is counting attachments. ``0`` for a text-only
            message and for a tombstone.

            Both fields are read from the message's own stored descriptors,
            in the query the list already runs. Neither costs a CDN call, and
            a client that wants the descriptors themselves (keys, previews,
            durations) opens the conversation — this is still a projection.
    """

    seq: int
    kind: str
    created_at: datetime
    sender_id: Optional[str] = None
    body_preview: Optional[str] = None
    preview_reason: Optional[str] = None
    attachment_types: List[str] = field(default_factory=list)
    attachment_count: int = 0


@dataclass
class ConversationResponse:
    """A conversation (thread).

    Attributes:
        id: Conversation id (UUID).
        kind: ``direct`` / ``group`` / ``support``.
        membership: ``explicit`` (the participants are the membership) or
            ``scope`` (a ROOM: every member of ``scope_key`` reads and writes;
            ``participants`` lists only those who have opened it).
        title: The room's topic, blank when the header is the counterpart or
            the subject card.
        scope_key: Opaque host scope (workspace/org/tenant).
        support_status: ``open`` / ``pending`` / ``resolved`` (empty for
            direct/group).
        assigned_operator_id: Assigned support operator, if any.
        last_seq: High-water mark of message seq in this conversation.
        unread_count: Messages newer than the requesting user's read marker,
            authored by others.
        stream_key: The realtime stream this conversation lives on
            (``chat:conv:<id>``). Present on every conversation, always — a
            client is never left to guess where the live path is, and a UI
            that ignores this field is visibly ignoring something rather than
            silently defaulting to a timer.
        socket_path: Where to open it (``ws/chat/<id>``), relative to the
            deployment's WebSocket prefix.
        subject: What the thread is about, with its rendered card inlined —
            or ``null`` for a thread about nothing in particular, which is
            every thread a generic chat opens. Resolved in ONE batched call
            per subject type for a whole page, never one per conversation.
        last_message: The line this row draws under the title, or ``null``.
            See :class:`LastMessageResponse`; ``null`` means a thread nobody
            has written in yet. Annotated for a whole page inside the list's
            own query — a row is never worth a request of its own.
        participants: The conversation's participants.
        created_at: Creation time.
        updated_at: Last-activity time.
        left_at: When the REQUESTING user left this thread — ``null`` while
            they are in it. The same instant as their own row in
            ``participants``, lifted to the top level because it is the one
            participant field a row's own rendering depends on. ``null`` on
            every row of the default list (a thread you left is not on it) and
            never ``null`` on ``?left=true``, which orders by this value,
            newest departure first.
        cleared_at: Where the REQUESTING user's history of this thread starts
            — ``null`` until they clear it (``POST
            /conversations/{id}/clear``). Everything created at or before this
            instant is already gone from what this caller is served: it is not
            in the message list, not in ``unread_count``, not in
            ``last_message`` and not found by ``?search=``. It is here so a
            client can say "history cleared" instead of drawing a thread that
            merely looks empty, and so an open socket knows where to cut the
            bubbles it is holding.

            **The caller's own, and nobody else's.** It is deliberately not on
            :class:`ParticipantResponse` beside ``left_at``: clearing changes
            nothing the other party can observe, and a field telling one
            person that the other tidied their view of the thread would make
            a private act into a notification. Nothing else moves — the
            messages exist, the counterpart's thread is untouched, and the
            next message either side writes is after the mark and shows
            normally.
        access_mode: Who reads this ROOM — ``scope`` (every scope member),
            ``restricted`` (participants the host named plus holders of a
            capability) or ``staff`` (capability holders only); blank on an
            explicit thread. The subject type's access policy decides it, per
            room and at every read (``stapel_chat.access``).
        can_post: Whether the REQUESTING user may post here now. False when a
            room's ``write_capability`` is not theirs; a client hides the
            compose box rather than learning it from a refused send. False
            in a closed room.
        description: What the room is for (rooms; blank elsewhere).
        state: ``open`` or ``closed`` (read-only for everyone). Always
            ``open`` on an explicit thread.
        hidden: Off the default list (``?hidden=true`` lists these).
        pinned: Pinned first (``?pinned=true`` lists these).
    """

    id: str
    kind: str
    scope_key: str
    support_status: str
    last_seq: int
    unread_count: int
    created_at: datetime
    updated_at: datetime
    stream_key: str = ""
    socket_path: str = ""
    assigned_operator_id: Optional[str] = None
    subject: Optional[SubjectResponse] = None
    last_message: Optional[LastMessageResponse] = None
    participants: List[ParticipantResponse] = field(default_factory=list)
    left_at: Optional[datetime] = None
    cleared_at: Optional[datetime] = None
    membership: str = "explicit"
    title: str = ""
    access_mode: str = ""
    can_post: bool = True
    description: str = ""
    state: str = "open"
    hidden: bool = False
    pinned: bool = False


# ── Request DTOs ────────────────────────────────────────────────────────


@dataclass
class CreateConversationRequest:
    """Create a conversation.

    Attributes:
        kind: ``direct`` / ``group`` / ``support``. For ``direct`` supply
            exactly one other participant; ``support`` opens a thread for the
            requesting user (no other participants).
        participant_ids: Other participants to add (the requesting user is
            always a participant).
        subject_type: What this thread is about, by registered type. Supply
            both subject fields or neither. **For a direct thread the subject
            is part of the thread's identity**: the same pair asking about a
            different subject get a different thread, where before 0.6.0 they
            were folded into the one thread they were allowed to have.
        subject_key: The opaque key within that type. Never parsed here.
        scope_key: Ignored — the scope is resolved server-side from the
            SCOPE_PROVIDER seam; present for symmetry only.
        membership: ``explicit`` (default — the participants are the
            membership) or ``scope``: a ROOM every member of the caller's
            scope reads and writes. A room is ``kind=group`` with no
            ``participant_ids``, and creating one needs the scope provider's
            ``can_manage_rooms``.
        title: The room's topic (optional, ≤200 chars).
        description: What the room is for (optional, rooms only).
    """

    kind: str = "direct"
    participant_ids: List[str] = field(default_factory=list)
    subject_type: str = ""
    subject_key: str = ""
    scope_key: str = ""
    membership: str = "explicit"
    title: str = ""
    description: str = ""


@dataclass
class UpdateRoomRequest:
    """Change a ROOM's card. Every field optional; an omitted field is left
    alone, and a request that changes nothing changes nothing (no event, no
    system line, no live frame).

    Attributes:
        title: New title (≤200 chars).
        description: New description (≤2000 chars; blank clears it).
        state: ``open`` or ``closed``. Closed is read-only for everyone —
            send, edit and delete are refused with
            ``error.403.chat_room_closed`` — and posts a system line
            ``chat.room.closed:<actor id>`` (``chat.room.reopened:<actor id>``
            on the way back).
        hidden: Take the room off the default conversation list (``true``)
            or put it back. A hidden room stays readable by id and is listed
            by ``GET /conversations?hidden=true``.
        pinned: Pin the room first (``GET /conversations?pinned=true``).
    """

    title: Optional[str] = None
    description: Optional[str] = None
    state: Optional[str] = None
    hidden: Optional[bool] = None
    pinned: Optional[bool] = None


@dataclass
class SendMessageRequest:
    """Post a message.

    There is deliberately **no draft**. A compose box is client state; the
    server has one verb, and it is "send". A server-side draft concept would
    put a save round trip between the Enter key and the message, which is
    precisely the thing that must not exist.

    Attributes:
        body: Message text (required unless attachments are supplied).
        attachments: Render descriptors, or bare CDN ref strings for the
            pre-0.3 form.
        reply_to: Message id being replied to (must be in this conversation).
        mention_ids: Users this message mentions (≤50). Readers of the
            conversation among them are notified when the deployment set
            ``NOTIFICATION_TYPES["mention"]``; the rest are ignored. The
            body's own rendering of a mention is the client's.
        client_msg_id: Sender-generated idempotency key. Retrying the same
            send with the same id returns the first message instead of
            posting a second one.
    """

    body: str = ""
    attachments: List[Dict[str, Any]] = field(default_factory=list)
    reply_to: Optional[str] = None
    client_msg_id: str = ""
    mention_ids: List[str] = field(default_factory=list)


@dataclass
class HideMessageRequest:
    """Hide a message (moderators). ``reason`` is shown to moderators only."""

    reason: str = ""


@dataclass
class MoveMessageRequest:
    """Move a message to another room of the same scope (moderators).

    Attributes:
        conversation_id: The target room.
    """

    conversation_id: str


@dataclass
class EditMessageRequest:
    """Replace a message's body. Author only.

    Attributes:
        body: The new text. An edit cannot empty a message — deleting is the
            verb for that, and it leaves a tombstone.
    """

    body: str


@dataclass
class MarkReadRequest:
    """Advance the requesting user's read/delivery markers.

    Attributes:
        upto_seq: seq of the newest message now considered read.
        delivered_upto_seq: seq of the newest message the client holds. Omit
            (or 0) to leave the delivery marker alone. Both markers only ever
            move forward.
    """

    upto_seq: int
    delivered_upto_seq: int = 0


@dataclass
class ActivityRequest:
    """Announce what the caller is doing right now.

    Attributes:
        state: A name from the open activity registry — ``typing``,
            ``recording_audio``, ``sending_video``, ``uploading_file``,
            ``idle``, plus whatever the host registered.
    """

    state: str
