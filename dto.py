"""Dataclass DTOs — the API models of stapel-chat (never ORM instances)."""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

from .schema_fields import ByteSizeField


@dataclass
class ParticipantResponse:
    """A conversation participant.

    Attributes:
        user_id: The participant's user id.
        role: ``member`` or ``operator``.
        last_read_seq: seq of the newest message this participant has read; while a block separates the two people of a direct thread (either way round), the other person's is the seq of their own last message there. Not guaranteed to be monotonic: clients MUST keep the highest value they have seen (a block, a repaired marker or an erased last message can show a lower one).
        last_delivered_seq: seq of the newest message their client acknowledged receiving — a weaker fact than read, so a UI that draws one tick and two ticks needs both; held behind a block, and not guaranteed to be monotonic, like ``last_read_seq``.
        online: Whether THIS participant is connected right now, derived on the server from their own sockets (:mod:`stapel_chat.presence`) and never from the reader's.
            A client that renders "online" from its own socket state is
            stating that its own network is up and labelling it with somebody
            else's name; that is the bug this field exists to delete.
        last_seen_at: When they were last connected or active — what a header renders when ``online`` is false ("last seen 5 minutes ago"); ``null`` means this deployment has never seen them connect, which is distinct from "seen long ago".
            A UI can then say nothing rather than invent a date.
        online_until: The lease deadline of ``online`` (:mod:`stapel_chat.presence`): a reader must stop treating ``online`` as true at this instant, exactly as the server does; ``null`` when this deployment has never seen them connect.
            It is here because a lease running out is a SILENT transition: a
            flip is announced from a disconnect, and a socket that dies
            without one (a killed tab, a lost worker) produces no event at
            all — the server heals on its own clock, and a client that cannot
            see the deadline never learns.
        left_at: When this participant LEFT the thread, or ``null`` while they are still in it; a UI renders it as "left", never as "removed", because leaving takes nothing away from anybody else and the marker clears the moment anyone writes.
            It is the durable half of the ``chat.participant.left`` system
            line — the same discipline the read markers follow, so a client
            that was not there when the line was posted reads the state
            instead of replaying history
            (:func:`stapel_chat.services.leave_conversation`).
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
        key: Opaque CDN ref (``<type>/<hash>``) — the only field this module stores by itself; the bytes are never here; ``null`` for a ``location``, which is not a CDN object.
        type: Registry type, and the CDN's media ``kind``: ``image`` / ``gif`` / ``video`` / ``audio`` / ``file`` out of the box, ``location`` when ``LOCATION_ATTACHMENTS`` is on, plus whatever the host registered (an open set, not an enum).
        mime: Content type.
        bytes: Byte size of the original.
        name: Original filename (documents).
        ext: Lowercase extension (documents).
        width: Pixel width (image/gif/video).
        height: Pixel height (image/gif/video).
        aspect: ``width / height`` — the number that reserves the box before the image arrives, which is what stops the list jumping.
        square: Whether the asset is square within a pixel.
        animated: Whether it moves, so a UI offers a play affordance rather than treating it as a still.
        duration_ms: Playback length (audio/video); ``null`` means **unmeasured**, never zero — a zero-length voice message and an unmeasured one are different facts.
        preview_b64: The inline placeholder as a ``data:image/webp;base64,…`` URI, bounded by the CDN's byte budget.
        preview_kind: What ``preview_b64`` depicts — ``blur`` (a 16px LQIP), ``poster`` (a video frame), ``waveform`` (a voice amplitude strip), or ``null`` (a document: nothing but an icon).
            It is a **separate field on purpose**: it follows from ``type``,
            so it is known before any preview exists and a client can reserve
            the right-shaped placeholder immediately.
        poster_url: A video's full poster image, present only once the poster actually exists — never derived from the hash.
        meta_status: ``ok`` / ``partial`` / ``missing``.
        meta_reason: Why the status is not ``ok`` (``ffmpeg_missing``, ``not_generated``, ``preview_over_budget``, ``unknown_ref``, ``not_authorized``, ``cdn_unavailable``, …), or null when it is; a degraded attachment stays renderable.
            This is what lets a client tell "still generating" from "this
            deployment has no ffmpeg" and draw the right placeholder.
        variants: Per-tier CDN geometry ``[{tier, branch, url, width, height}]`` for a responsive ``srcset``, resolved for each read and never stored.
            A private object's URL is a signed link that expires (stapel-cdn
            ``SIGNED_MEDIA_TTL_SECONDS``).
        href: This module's stable link to the attachment (``…/messages/<id>/attachments/<index>``), which does not expire: every request re-checks the caller's access and redirects to a freshly resolved URL; ``null`` for a non-media type, when no CDN metadata is configured, or for a file served without a link (``meta_reason: "not_authorized"``).
            Use it for anything kept past a page view — a download link, an
            e-mail, a push notification.
        lat: Latitude of a ``location`` in degrees, -90..90 (stapel-geo's name); ``null`` on every other type.
        lon: Longitude of a ``location`` in degrees, -180..180; ``null`` on every other type.
        accuracy_radius_m: How far from the point the sender may be, in metres, as the device reported it; ``null`` when not reported or not a ``location``.
        title: A short label for the point (a place or address, at most 200 characters); ``null`` when none was given or not a ``location``.
    """

    key: Optional[str]
    type: str
    mime: Optional[str] = None
    bytes: Optional[int] = field(
        default=None,
        metadata={"serializer_field": ByteSizeField(required=False, allow_null=True)},
    )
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
    lat: Optional[float] = None
    lon: Optional[float] = None
    accuracy_radius_m: Optional[float] = None
    title: Optional[str] = None

    @classmethod
    def from_descriptor(cls, raw) -> "AttachmentResponse":
        """One stored or resolved descriptor -> this shape.

        Only the declared fields are lifted; a key the CDN added and this
        release has never heard of is not surfaced here (it still rides the
        socket's ``attachments``, which are raw JSON).
        """
        if isinstance(raw, str):  # pre-0.3 rows before the data migration
            raw = {"key": raw, "type": "file"}
        return cls(
            key=raw.get("key") or None,
            type=raw.get("type") or "file",
            mime=raw.get("mime"),
            bytes=raw.get("bytes"),
            name=raw.get("name"),
            ext=raw.get("ext"),
            width=raw.get("width"),
            height=raw.get("height"),
            aspect=raw.get("aspect"),
            square=raw.get("square"),
            animated=raw.get("animated"),
            duration_ms=raw.get("duration_ms"),
            preview_b64=raw.get("preview_b64"),
            preview_kind=raw.get("preview_kind"),
            poster_url=raw.get("poster_url"),
            meta_status=raw.get("meta_status") or "missing",
            meta_reason=raw.get("meta_reason"),
            variants=list(raw.get("variants") or []),
            href=raw.get("href"),
            lat=raw.get("lat"),
            lon=raw.get("lon"),
            accuracy_radius_m=raw.get("accuracy_radius_m"),
            title=raw.get("title"),
        )


@dataclass
class ReplyPreviewResponse:
    """What a reply quotes: enough to draw the quote without loading the
    original, and its ``seq`` to open the history around it.

    Computed from the original's row at every read, so a quote of a message
    deleted, hidden or moved since says so. Identical over REST, on the socket
    and in the ``chat.message`` / ``chat.message.edited`` Actions.

    Attributes:
        id: The original's id (the same value as the reply's ``reply_to``).
        seq: The original's place in the thread: ``GET …/messages?anchor=<seq>&direction=center`` opens the history around it.
        kind: The original's kind, ``text`` or ``system``.
        sender_id: The original's author; null for a system line and for an erased author.
        state: ``live``, ``deleted``, ``hidden`` or ``moved``. Only ``live`` carries text, attachment marks and a thumbnail.
            ``hidden`` is drawn the same way for every reader, its author and
            moderators included: they read a hidden message whole by id
            (``GET …/messages/{message_id}``), never through a quote.
        text: The text the quote draws: plain, one line, at most 140 characters; empty for every state but ``live``, for an attachment-only original and for a system line without a label.
        attachment_types: The original's DISTINCT attachment types in order of appearance (an open set, as on the inbox row's ``last_message``); empty unless ``live``.
        attachment_count: How many attachments the original carries; ``0`` unless ``live``.
        thumbnail: The original's first visual attachment (an image, GIF or video by its ``preview_kind``) in the ``AttachmentResponse`` shape, reference form: ``preview_b64``, ``aspect`` and ``href`` are set, ``variants`` is empty and ``poster_url`` null (no signed URL is issued for a quote); null when there is none or the original is not ``live``.
    """

    id: str
    seq: int
    kind: str
    state: str
    text: str = ""
    sender_id: Optional[str] = None
    attachment_types: List[str] = field(default_factory=list)
    attachment_count: int = 0
    thumbnail: Optional[AttachmentResponse] = None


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
        rev_seq: Position in the conversation's revision journal, changing on every edit, delete, hide and unhide — the realtime resume cursor, never a sort key.
        kind: ``text`` or ``system``.
        body: Message text — empty when only attachments are present, and empty on a tombstone (deleted, or hidden from this reader; see ``hidden``).
        reply_to: Quoted message id, if any.
        reply_preview: What the reply quotes, as it is now (see :class:`ReplyPreviewResponse`); null when ``reply_to`` is null, when this message is itself a tombstone or hidden from this reader, and, over REST and on a socket replay, when the original is at or before this reader's ``cleared_at`` (a live frame is shared by every subscriber and carries the thread's view).
        attachments: Render descriptors (see :class:`AttachmentResponse`), empty on a tombstone.
        client_msg_id: The sender's own idempotency key, echoed back so an optimistic bubble can be reconciled with the real row.
        edited: Whether the body was changed after posting.
        edited_at: When it was changed (null if never).
        deleted: Whether this is a tombstone.
        deleted_at: When it was deleted (null if live).
        hidden: Hidden by moderation. Over REST, only its author and holders of the scope's moderation capability (``ScopeProvider.can_moderate``) receive its ``body`` and ``attachments``; every other reader receives a tombstone (empty ``body`` and ``attachments``, ``hidden: true``, ``deleted: false``). Every shared surface — socket frames and replay, the inbox's ``last_message``, search and unread — carries it as that tombstone for everyone, its author and moderators included.
        hidden_at: When it was hidden (null if not).
        hidden_by: The moderator who hid it, shown to moderators only and empty for everyone else (empty too when a moderation verdict hid it).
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
    reply_preview: Optional[ReplyPreviewResponse] = None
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
        card: The provider's card, whose shape belongs to the provider, or ``null`` when the card could not be obtained (not that the subject is gone).
            A deleted subject typically answers a ``gone`` card rather than
            nothing.
        meta_status: ``ok`` / ``partial`` / ``missing`` — the attachment vocabulary, for the same reason: a degraded header stays renderable and says why.
        meta_reason: ``subject_type_unregistered`` / ``card_function_unreachable`` / ``card_function_failed`` / ``card_missing``, or null when the status is ``ok``.
            A header that could not be built says WHY rather than looking
            like a thread about nothing.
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
        seq: That message's position in the thread — the newest one in it — so a client can tell whether the line it holds is still the row's current one; it is NOT always equal to the conversation's ``last_seq``.
            That counter is shared with the revision journal and runs ahead
            of every ``seq`` as soon as anything in the thread is edited or
            deleted.
        kind: ``text`` or ``system``.
        sender_id: Author's user id, or null for a system line.
        created_at: When it was posted — what the row timestamps.
        body_preview: The text the row DRAWS for that line (plain, single-line, at most 140 characters), or ``null`` for a tombstone, a hidden message, an attachment-only message, or a system line this deployment gave no words; ``preview_reason`` names the case.
            These are the cases the conversation-list search excludes, from
            the same rule (``services.drawn_last_line``): a tombstone draws
            "deleted", never the body that was withdrawn, and a marker like
            ``video.call.ended:188`` is machine vocabulary — printing it at a
            reader is worse than printing nothing, so a deployment labels it
            in ``STAPEL_CHAT['SYSTEM_LINE_LABELS']`` or a client renders its
            own phrase. ``last_message`` itself is null only for a thread
            with no messages or with none but deleted system lines, which are
            never the last line.
        preview_reason: Why ``body_preview`` is ``null``: ``deleted`` (a tombstone), ``hidden`` (hidden by moderation, for every reader of the list including its author), ``attachment`` (a body-less message with attachments) or ``system`` (a system marker with no label); ``null`` when ``body_preview`` has words.
            A closed set: a new value is a contract change announced in the
            changelog. Decided once, in ``services.last_line_reason``, over
            the same columns ``body_preview`` is built from, so a client says
            "Message deleted" rather than guessing from ``kind`` alone.
        attachment_types: The DISTINCT attachment types the last message carries, **in order of appearance** (the first is the one the bubble leads with) — ``image`` / ``gif`` / ``video`` / ``audio`` / ``file``, or any type this deployment registered; empty for a message with no attachments and for a deleted or hidden message.
            The registry is OPEN (:mod:`stapel_chat.attachments`), so this is
            **not an enum**: a client maps the names it knows and falls back
            to its generic mark for the rest rather than switching
            exhaustively. It is what lets a row draw the picture mark for a
            picture where ``preview_reason: "attachment"`` alone says only
            that the line is a file.
        attachment_count: How many attachments that message carries — the total, not the number of distinct types, because a ``+N`` drawn next to two icons is counting attachments; ``0`` for a text-only message and for a deleted or hidden message.
            Both attachment fields are read from the message's own stored
            descriptors, in the query the list already runs. Neither costs a
            CDN call, and a client that wants the descriptors themselves
            (keys, previews, durations) opens the conversation — this is
            still a projection.
        attachment_kind: The one word for all of that message's attachments: ``photo`` for images alone, their common type (``audio``, ``video``, ``file``, …), ``mixed`` for several types, ``""`` for none and for a deleted or hidden message.
            An open set, like ``attachment_types``. The same rule names the
            attachments in a message notification
            (``attachments.attachment_kind``).
        body: For a ``system`` line, the message's ``body`` exactly as the message response carries it: the event's code, with its argument after a colon where it has one (``video.call.ended:188``); ``""`` for a ``text`` line and for a hidden one.
            A client words it with the code it uses on the message itself.
            ``body_preview`` keeps the deployment's label where one is
            configured. It is read off the same row, under the same bounds, as
            the preview, and every reader of the list row gets it; in the
            support queue that includes an operator who may take the thread
            and does not read its messages yet.
    """

    seq: int
    kind: str
    created_at: datetime
    sender_id: Optional[str] = None
    body_preview: Optional[str] = None
    preview_reason: Optional[str] = None
    attachment_types: List[str] = field(default_factory=list)
    attachment_count: int = 0
    attachment_kind: str = ""
    body: str = ""


@dataclass
class ConversationResponse:
    """A conversation (thread).

    Attributes:
        id: Conversation id (UUID).
        kind: ``direct`` / ``group`` / ``support``.
        membership: ``explicit`` (the participants are the membership) or ``scope`` (a ROOM: every member of ``scope_key`` reads and writes, and ``participants`` lists only those who have opened it).
        title: The room's topic, blank when the header is the counterpart or the subject card.
        scope_key: Opaque host scope (workspace/org/tenant).
        support_status: ``open`` / ``pending`` / ``resolved`` on a support thread, empty on direct and group threads.
        assigned_operator_id: Assigned support operator, if any.
        last_seq: High-water mark of message seq in this conversation.
        unread_count: Messages newer than the requesting user's read marker, authored by others.
        stream_key: The realtime stream this conversation lives on (``chat:conv:<id>``), present on every conversation.
            A client is never left to guess where the live path is, and a UI
            that ignores this field is visibly ignoring something rather than
            silently defaulting to a timer.
        socket_path: Where to open the conversation socket (``ws/chat/<id>``), relative to the deployment's WebSocket prefix.
        subject: What the thread is about, with its rendered card inlined, or ``null`` for a thread about nothing in particular (every thread a generic chat opens).
            Resolved in ONE batched call per subject type for a whole page,
            never one per conversation.
        last_message: The line this row draws under the title (see :class:`LastMessageResponse`), or ``null`` for a thread with no line to draw.
            Annotated for a whole page inside the list's own query — a row is
            never worth a request of its own.
        participants: The conversation's participants.
        created_at: Creation time.
        updated_at: Last-activity time.
        left_at: When the REQUESTING user left this thread, or ``null`` while they are in it: ``null`` on every row of the default list and never ``null`` on ``?left=true``, which orders by it, newest departure first.
            The same instant as their own row in ``participants``, lifted to
            the top level because it is the one participant field a row's own
            rendering depends on.
        cleared_at: Where the REQUESTING user's history of this thread starts, or ``null`` until they clear it (``POST /conversations/{id}/clear``); everything created at or before it is gone from what this caller is served — the message list, ``unread_count``, ``last_message`` and ``?search=``.
            It is here so a client can say "history cleared" instead of
            drawing a thread that merely looks empty, and so an open socket
            knows where to cut the bubbles it is holding.

            **The caller's own, and nobody else's.** It is deliberately not on
            :class:`ParticipantResponse` beside ``left_at``: clearing changes
            nothing the other party can observe, and a field telling one
            person that the other tidied their view of the thread would make
            a private act into a notification. Nothing else moves — the
            messages exist, the counterpart's thread is untouched, and the
            next message either side writes is after the mark and shows
            normally.
        access_mode: Who reads this ROOM: ``scope`` (every scope member), ``restricted`` (participants the host named plus holders of a capability) or ``staff`` (capability holders only); blank on an explicit thread.
            The subject type's access policy decides it, per room and at every
            read (``stapel_chat.access``).
        can_post: Whether the REQUESTING user may post here now — false in a closed room and where a room's ``write_capability`` is not theirs, so a client hides the compose box rather than learning it from a refused send.
        description: What the room is for (rooms; blank elsewhere).
        state: ``open`` or ``closed``; a closed room is read-only for everyone but stays readable, by id and in history, for its readers, and an explicit thread is always ``open``.
        hidden: Off the default list (``?hidden=true`` lists these); a hidden room stays readable by id for every reader it admits.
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
        kind: ``direct`` / ``group`` / ``support``; ``direct`` takes exactly one other participant, and ``support`` opens a thread for the requesting user with no other participants.
        participant_ids: Other participants to add (the requesting user is always a participant). A group takes at most ``max_group_participants`` of them (capabilities), repeats and the requesting user not counted.
        subject_type: What this thread is about, by registered type; supply both subject fields or neither, and note that for a direct thread the subject is part of the thread's identity (the same pair asking about a different subject get a different thread).
        subject_key: The opaque key within that type. Never parsed here.
        scope_key: Ignored — the scope is resolved server-side from the SCOPE_PROVIDER seam; present for symmetry only.
        membership: ``explicit`` (default — the participants are the membership) or ``scope`` (a ROOM every member of the caller's scope reads and writes: ``kind=group``, no ``participant_ids``, and the scope provider's ``can_manage_rooms`` to create it).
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
        state: ``open`` or ``closed``; closing makes the room read-only for everyone (send, edit and delete answer ``error.403.chat_room_closed``) while its history stays readable, and posts the system line ``chat.room.closed:<actor id>`` (``chat.room.reopened:<actor id>`` on the way back).
            Any other value answers ``error.400.chat_invalid_room_state``.
        hidden: ``true`` takes the room off the default conversation list, ``false`` puts it back; a hidden room stays readable by id for every reader it admits and is listed by ``GET /conversations?hidden=true``.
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
        attachments: Render descriptors, or bare CDN ref strings for the pre-0.3 form; a ``location`` carries ``lat``/``lon`` (and optionally ``accuracy_radius_m``, ``title``) and no ``key``.
        reply_to: Message id being replied to (must be in this conversation).
        mention_ids: User ids this message mentions (at most 50); the readers of the conversation among them are notified when the deployment enabled ``NOTIFICATION_TYPES["mention"]``, and the rest (and malformed entries) are ignored.
            The body's own rendering of a mention is the client's.
        client_msg_id: Sender-generated idempotency key: retrying the same send with the same id returns the first message instead of posting a second one.
    """

    body: str = ""
    attachments: List[Dict[str, Any]] = field(default_factory=list)
    reply_to: Optional[str] = None
    client_msg_id: str = ""
    mention_ids: List[str] = field(default_factory=list)


@dataclass
class HideMessageRequest:
    """Hide a message (moderators). ``reason`` is shown to moderators only.

    Attributes:
        reason: Why the message is hidden, in the moderator's own words — optional, at most 500 characters, and shown back to moderators only (``hide_reason``; blank for everyone else).
    """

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
        body: The new text, which cannot be empty — deleting is the verb for that, and it leaves a tombstone.
    """

    body: str


@dataclass
class MarkReadRequest:
    """Advance the requesting user's read/delivery markers.

    Attributes:
        upto_seq: seq of the newest message now considered read.
        delivered_upto_seq: seq of the newest message the client holds; omit it (or send 0) to leave the delivery marker alone. A number below the stored marker is ignored.
    """

    upto_seq: int
    delivered_upto_seq: int = 0


@dataclass
class ActivityRequest:
    """Announce what the caller is doing right now.

    Attributes:
        state: A name from the open activity registry — ``typing``, ``recording_audio``, ``sending_video``, ``uploading_file``, ``idle``, plus whatever the host registered (an open set, not an enum).
    """

    state: str


@dataclass
class AttachmentTypeInfo:
    """One attachment type this deployment accepts (the open registry).

    Attributes:
        name: The type, as ``AttachmentResponse.type`` and a send's ``attachments[].type`` spell it.
        preview_kind: What its ``preview_b64`` depicts (``blur`` / ``poster`` / ``waveform``), or null for none — known from the type, so a client reserves the right placeholder before any preview exists.
        media: Whether it is a CDN object (sent with a ``key``).
        point: Whether it is a map point (``lat`` / ``lon``, no ``key``).
        fields: The fields a client may expect populated for it — a rendering contract, not a validation rule.
    """

    name: str
    preview_kind: Optional[str] = None
    media: bool = False
    point: bool = False
    fields: List[str] = field(default_factory=list)


@dataclass
class ActivityStateInfo:
    """One activity state a client may announce (the open registry).

    Attributes:
        name: The state, as ``POST …/activity`` and the socket's ``activity`` frame take it.
        ttl_s: The receiver's expiry hint in seconds; re-announce no faster than this.
    """

    name: str
    ttl_s: int


@dataclass
class ChatCapabilitiesResponse:
    """What this deployment's chat accepts, read at request time.

    The runtime half of ``docs/capabilities.json``: the axes a client shapes
    its UI by (a location button, an attachment picker, a length counter, an
    edit affordance), with this deployment's values. Server-only settings —
    providers, timeouts, caches, function names — are not here.

    Attributes:
        chat_kinds: Conversation kinds that may be created (``CHAT_KINDS``). Existing rooms (``membership: scope``) are not limited by it: read each one's ``can_post``.
        attachments: Whether a message may carry attachments at all (``ATTACHMENTS``); when false every type below is refused.
        location_attachments: Whether the builtin ``location`` type is on (``LOCATION_ATTACHMENTS``).
        attachment_types: Every type a send may name (``ATTACHMENT_TYPES`` merged over the builtins), in registry order.
        attachment_metadata: ``cdn`` (the server describes every media attachment) or ``client`` (the server stores what the client sends: send ``aspect``, ``preview_b64`` and the rest yourself) (``ATTACHMENT_METADATA``).
        max_attachments: Attachments per message (``MAX_ATTACHMENTS``).
        max_group_participants: Other people one group may be created with (``MAX_GROUP_PARTICIPANTS``).
        blocks_enforced: Whether a block closes direct threads in this deployment (``BLOCK_ENFORCEMENT`` and a provider that can serve it). Says nothing about any person.
        workspace_boundary: Whether the workspace boundary is on here (``WORKSPACE_BOUNDARY`` resolved): a group reaches those who share an active workspace with its owner, mentions and presence likewise. Direct threads follow it too unless the host names its own ``DIRECT_MESSAGE_AUTHORIZER``.
        disabled_kinds_readable: Whether threads of a kind missing from ``chat_kinds`` are still listed and read (``DISABLED_KINDS_READABLE``). Nobody writes into them either way (403 ``chat_kind_disabled``).
        max_preview_b64_bytes: Ceiling on an inline ``preview_b64`` data URI a client sends (``MAX_PREVIEW_B64_BYTES``).
        max_body_length: Characters in one message body (``MAX_BODY_LENGTH``).
        edit_window_s: Seconds after posting an author may still edit; ``0`` = no deadline (``EDIT_WINDOW_S``).
        activity_states: Every activity state a client may announce (``ACTIVITY_STATES`` merged over the builtins), by name.
        subject_types: Subject types a conversation may be about (``SUBJECT_TYPES``), names only.
        moderation_target_type: The stapel-moderation target type a report about a message names (``MODERATION_TARGET_TYPE``); empty when messages are not reportable here.
        direct_message_push: Whether a message in a direct thread notifies the other person (``DIRECT_MESSAGE_PUSH`` with a notification type named).
        viewing_lease_s: Seconds one socket ``viewing`` frame holds back the caller's own direct-message notification for that thread (``VIEWING_LEASE_S``): repeat it every ~4 seconds while the thread is on screen and send ``active: false`` when it no longer is; ``0`` = the frame changes nothing here.
    """

    chat_kinds: List[str]
    attachments: bool
    location_attachments: bool
    attachment_types: List[AttachmentTypeInfo]
    attachment_metadata: str
    max_attachments: int
    max_group_participants: int
    blocks_enforced: bool
    workspace_boundary: bool
    disabled_kinds_readable: bool
    max_preview_b64_bytes: int = field(metadata={"serializer_field": ByteSizeField()})
    max_body_length: int
    edit_window_s: int
    activity_states: List[ActivityStateInfo]
    subject_types: List[str]
    moderation_target_type: str
    direct_message_push: bool
    viewing_lease_s: int
