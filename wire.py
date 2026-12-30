"""The socket payloads, declared once and built from the declaration.

Every payload chat puts on a socket is built by :meth:`Payload.build`, which
refuses a field set that differs from the declaration — so the declaration
below is not a description of the frames, it is the thing that makes them.
``docs/wire.json`` is rendered from it (``python -m stapel_chat._wire``), and
``tests/test_wire_artifact.py`` drives both consumers end to end and checks
every frame that reaches a client against that artifact, both ways.

The envelope around these payloads (``{v, type, stream, payload, seq}``), the
protocol frames (``hello``, ``welcome``, ``replay_done``, ``resync``, ``kick``,
``ping``/``pong``, ``error``) and the close codes are stapel-realtime's, and
the artifact references them rather than restating them.

Plain data: no Django import, so the realtime builders can use it and a
schema tool can read it without a configured host.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any

UUID = "uuid"
DATE_TIME = "date-time"


@dataclass(frozen=True)
class Field:
    """One payload key.

    ``required`` matters for client frames only: a server payload always
    carries every declared key, ``null`` where ``nullable`` allows it.
    ``enum_source`` names a ``TextChoices`` class (``module:Class``) whose
    values close the field; it is resolved when the schema is rendered, so
    this module never imports Django.
    """

    name: str
    type: str
    description: str
    nullable: bool = False
    format: str | None = None
    minimum: int | None = None
    required: bool = True
    enum_source: str | None = None
    items: dict | None = None
    ref: str | None = None
    schema: dict | None = None

    def json_schema(self) -> dict[str, Any]:
        if self.schema is not None:
            schema = dict(self.schema)
            if self.nullable:
                schema = {"anyOf": [schema, {"type": "null"}]}
            schema["description"] = self.description
            return schema
        if self.ref is not None:
            schema: dict[str, Any] = {"$ref": f"#/$defs/{self.ref}"}
            if self.nullable:
                schema = {"anyOf": [schema, {"type": "null"}]}
            schema["description"] = self.description
            return schema
        schema = {"type": [self.type, "null"] if self.nullable else self.type}
        if self.format:
            schema["format"] = self.format
        if self.minimum is not None:
            schema["minimum"] = self.minimum
        if self.enum_source:
            values = _choices(self.enum_source)
            schema["enum"] = values + [None] if self.nullable else values
        if self.items is not None:
            schema["items"] = dict(self.items)
        schema["description"] = self.description
        return schema


@dataclass(frozen=True)
class Payload:
    """A payload shape. ``strict`` payloads (everything the server sends)
    carry exactly the declared keys; a client frame may carry more, and the
    server ignores what it does not read."""

    name: str
    description: str
    fields: tuple[Field, ...]
    strict: bool = True
    notes: tuple[str, ...] = field(default=())

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(f.name for f in self.fields)

    def build(self, **values: Any) -> dict[str, Any]:
        """The payload, in declared key order. A key set that differs from
        the declaration is a programming error, raised before anything is
        sent: a field cannot reach the wire without reaching the contract."""
        names = self.names
        if set(values) != set(names):
            missing = sorted(set(names) - set(values))
            extra = sorted(set(values) - set(names))
            raise TypeError(
                f"{self.name} payload does not match its declaration in "
                f"stapel_chat.wire (missing {missing}, undeclared {extra})"
            )
        return {name: values[name] for name in names}

    def json_schema(self) -> dict[str, Any]:
        schema: dict[str, Any] = {
            "title": self.name,
            "description": self.description,
            "type": "object",
            "properties": {f.name: f.json_schema() for f in self.fields},
            "required": [f.name for f in self.fields if f.required],
            "additionalProperties": not self.strict,
        }
        if self.notes:
            schema["$comment"] = " ".join(self.notes)
        return schema


def _choices(path: str) -> list[str]:
    from importlib import import_module

    module, _, name = path.partition(":")
    return [str(v) for v in getattr(import_module(module), name).values]


# ── attachment inputs (REST SendMessageRequest and the socket send) ─────


def _nullable(schema: dict, openapi: bool) -> dict:
    if openapi:
        return {**schema, "nullable": True}
    return {**schema, "type": [schema["type"], "null"]}


def attachment_input_schema(*, openapi: bool) -> dict:
    """One inbound attachment, as REST and the socket take it.

    Three shapes: a keyed descriptor (a CDN object), a ``location`` (a map
    point, no key) and the pre-0.3 bare ref string. ``openapi`` renders the
    nullable fields in OpenAPI 3.0's dialect (``nullable``) instead of JSON
    Schema's (a ``null`` type), the one difference between the two artifacts.
    The location shape closes its properties, so a body with a ``key`` is
    never a location and the shapes do not overlap.
    """
    keyed = {
        "type": "object",
        "title": "KeyedAttachmentInput",
        "required": ["key", "type"],
        "properties": {
            "key": {"type": "string", "description": "Opaque CDN ref (<type>/<hash>)."},
            "type": {
                "type": "string",
                "description": (
                    "Attachment type from the OPEN registry — image / gif / "
                    "video / audio / file out of the box, plus whatever "
                    "STAPEL_CHAT['ATTACHMENT_TYPES'] adds."
                ),
            },
        },
        # A location is never keyed; the server refuses one with a key.
        "not": {"required": ["type"], "properties": {"type": {"enum": ["location"]}}},
        "additionalProperties": True,
    }
    location = {
        "type": "object",
        "title": "LocationAttachmentInput",
        "description": (
            "A map point, accepted when STAPEL_CHAT['LOCATION_ATTACHMENTS'] "
            "is on. Not a CDN object: no key."
        ),
        "required": ["type", "lat", "lon"],
        "properties": {
            "type": {"type": "string", "enum": ["location"]},
            "lat": {
                "type": "number", "minimum": -90, "maximum": 90,
                "description": "Latitude in degrees (stapel-geo's name).",
            },
            "lon": {
                "type": "number", "minimum": -180, "maximum": 180,
                "description": "Longitude in degrees (stapel-geo's name).",
            },
            "accuracy_radius_m": _nullable(
                {"type": "number", "minimum": 0,
                 "description": "Reported accuracy, metres."},
                openapi,
            ),
            "title": _nullable(
                {"type": "string", "maxLength": 200,
                 "description": "Short label (a place or address); trimmed."},
                openapi,
            ),
        },
        "additionalProperties": False,
    }
    bare = {"type": "string", "description": "Bare CDN ref (pre-0.3 form)."}
    return {"oneOf": [keyed, location, bare]}


# ── server → client ──────────────────────────────────────────────────────

ATTACHMENT_ITEM = {
    "type": "object",
    "required": ["key", "type", "href"],
    "additionalProperties": True,
    "description": (
        "The same render descriptor REST returns as AttachmentResponse "
        "(docs/schema.json), resolved for this delivery: URL fields are "
        "signed at push time on a live frame and at replay time on a replay. "
        "href is the module's own non-expiring link."
    ),
    "properties": {
        "key": {
            "type": ["string", "null"],
            "description": "Opaque CDN ref; null for a location.",
        },
        "type": {"type": "string", "description": "Open registry name."},
        "href": {
            "type": ["string", "null"],
            "description": "Stable link; null for a type with no CDN object.",
        },
        "lat": {
            "type": ["number", "null"],
            "minimum": -90,
            "maximum": 90,
            "description": "Latitude of a location, degrees.",
        },
        "lon": {
            "type": ["number", "null"],
            "minimum": -180,
            "maximum": 180,
            "description": "Longitude of a location, degrees.",
        },
        "accuracy_radius_m": {
            "type": ["number", "null"],
            "minimum": 0,
            "description": "Reported accuracy of a location, metres.",
        },
        "title": {
            "type": ["string", "null"],
            "maxLength": 200,
            "description": "Short label of a location.",
        },
    },
}

#: The thumbnail of a quote: REST's AttachmentResponse, reference form.
THUMBNAIL = {
    "type": "object",
    "required": ["key", "type", "href", "preview_b64", "preview_kind", "aspect"],
    "additionalProperties": True,
    "description": (
        "The original's first visual attachment in REST's AttachmentResponse "
        "shape (every key present, null where unknown), reference form: "
        "variants is empty and poster_url null, no signed URL is issued for "
        "a quote; preview_b64 and aspect draw it at once, href opens it."
    ),
    "properties": {
        "key": {"type": ["string", "null"], "description": "Opaque CDN ref."},
        "type": {"type": "string", "description": "Open registry name."},
        "href": {"type": ["string", "null"], "description": "Stable link."},
        "preview_b64": {"type": ["string", "null"], "description": "Inline placeholder data URI."},
        "preview_kind": {"type": ["string", "null"], "description": "blur or poster."},
        "aspect": {"type": ["number", "null"], "description": "width / height."},
    },
}

REPLY_PREVIEW = Payload(
    name="reply_preview",
    description=(
        "What a reply quotes, as the original is NOW (computed at read time, "
        "never stored): a quote of a message deleted, hidden or moved since "
        "says so. Only a live original carries text, attachment marks and a "
        "thumbnail; a hidden one is drawn hidden for every reader."
    ),
    fields=(
        Field("id", "string", "The original's id (equals reply_to).", format=UUID),
        Field(
            "seq", "integer",
            "The original's place in the thread: GET .../messages?anchor=<seq>"
            "&direction=center opens the history around it.",
            minimum=1,
        ),
        Field("kind", "string", "text or system.", enum_source="stapel_chat.models:MessageKind"),
        Field(
            "state", "string",
            "live, deleted, hidden or moved.",
            enum_source="stapel_chat.models:ReplyState",
        ),
        Field(
            "text", "string",
            "The line the quote draws: plain, one line, at most 140 "
            "characters; empty unless live, for an attachment-only original "
            "and for an unlabelled system line.",
        ),
        Field(
            "sender_id", "string",
            "The original's author; null for a system line and for an erased author.",
            nullable=True, format=UUID,
        ),
        Field(
            "attachment_types", "array",
            "Distinct attachment types in order of appearance (an open set); empty unless live.",
            items={"type": "string"},
        ),
        Field("attachment_count", "integer", "How many attachments; 0 unless live.", minimum=0),
        Field(
            "thumbnail", "object",
            "The first image, GIF or video attachment; null when none or not live.",
            nullable=True, schema=THUMBNAIL,
        ),
    ),
)

MESSAGE = Payload(
    name="message",
    description=(
        "One message, or its tombstone. Carried by the journal frames replay "
        "and live. A deleted message keeps message_id, conversation_id, seq, "
        "rev_seq and created_at; body is empty, attachments empty, sender_id "
        "null when the author was erased, deleted true."
    ),
    fields=(
        Field("message_id", "string", "Message id. REST calls this field `id`.", format=UUID),
        Field("conversation_id", "string", "Owning conversation.", format=UUID),
        Field(
            "sender_id", "string",
            "Author; null for a system line and for an erased author.",
            nullable=True, format=UUID,
        ),
        Field(
            "seq", "integer",
            "Place in the thread: immutable and increasing, the sort key. Never a resume cursor. Not gapless: edits and deletes advance the same counter.",
            minimum=1,
        ),
        Field(
            "rev_seq", "integer",
            "Place in the revision journal, re-allocated on every edit and "
            "delete. Equal to the envelope seq of the frame that carries it.",
            minimum=1,
        ),
        Field("kind", "string", "text or system.", enum_source="stapel_chat.models:MessageKind"),
        Field("body", "string", "Text; empty on a tombstone and on an attachment-only message."),
        Field("reply_to", "string", "Quoted message id.", nullable=True, format=UUID),
        Field(
            "reply_preview", "object",
            "What the reply quotes, read from the original at delivery time; "
            "null when reply_to is null, on a tombstone and on a hidden "
            "message. REST's MessageResponse.reply_preview "
            "carries the same object.",
            nullable=True, ref="reply_preview",
        ),
        Field("attachments", "array", "Render descriptors; empty on a tombstone.", items=ATTACHMENT_ITEM),
        Field(
            "client_msg_id", "string",
            "The sender's idempotency key as stored (trimmed, at most 64 "
            "characters); null when the send carried none.",
            nullable=True,
        ),
        Field("edited", "boolean", "The body was replaced after posting."),
        Field("edited_at", "string", "When; null if never edited.", nullable=True, format=DATE_TIME),
        Field("deleted", "boolean", "This is a tombstone: purge the local copy of message_id."),
        Field("deleted_at", "string", "When; null while live.", nullable=True, format=DATE_TIME),
        Field("created_at", "string", "Creation time.", format=DATE_TIME),
        Field(
            "hidden", "boolean",
            "Hidden by a moderator or a moderation verdict. On the socket a "
            "hidden message always arrives with an empty body and no "
            "attachments (its author and moderators read it over REST); "
            "unhiding re-delivers it whole.",
        ),
        Field("hidden_at", "string", "When it was hidden; null if not.", nullable=True, format=DATE_TIME),
        Field(
            "hidden_by", "string",
            "Always empty on the socket: who hid a message is shown to "
            "moderators only, over REST, and a frame goes to every reader.",
        ),
        Field(
            "hide_reason", "string",
            "Always empty on the socket, for the same reason as hidden_by.",
        ),
        Field(
            "moved_from", "string",
            "Set on a moved message's copy: the id of the original (now a "
            "tombstone in the room it was moved from). Null otherwise.",
            nullable=True, format=UUID,
        ),
        Field(
            "moved_to", "string",
            "Set on the tombstone a moved message leaves behind: the id of "
            "its copy in the room it was moved to. Null otherwise.",
            nullable=True, format=UUID,
        ),
    ),
)

_CONVERSATION_ID = Field("conversation_id", "string", "The conversation.", format=UUID)
_USER_ID = Field("user_id", "string", "The participant this is about.", format=UUID)

READ_RECEIPT = Payload(
    name="chat.read",
    description=(
        "A participant's read marker moved forward. The durable answer is "
        "last_read_seq on the participant row over REST. Not sent in a "
        "direct thread between two people a block separates. Markers are not "
        "guaranteed to be monotonic when visibility changes (a block, a "
        "repaired marker, an erased last message): clients MUST keep the "
        "highest value they have seen."
    ),
    fields=(
        _CONVERSATION_ID,
        _USER_ID,
        Field("last_read_seq", "integer", "Message seq (not rev_seq) read up to.", minimum=0),
    ),
)

DELIVERED_RECEIPT = Payload(
    name="chat.delivered",
    description=(
        "A participant's delivery marker moved forward: their client holds "
        "the message, nobody has necessarily looked at it. Withheld "
        "behind a block, and not guaranteed to be monotonic, like chat.read."
    ),
    fields=(
        _CONVERSATION_ID,
        _USER_ID,
        Field("last_delivered_seq", "integer", "Message seq delivered up to.", minimum=0),
    ),
)

ACTIVITY = Payload(
    name="chat.activity",
    description=(
        "A participant is typing, recording, uploading, or any state the "
        "host registered (ACTIVITY_STATES, an open registry). No stop frame "
        "exists: the indicator expires after ttl_s unless renewed."
    ),
    fields=(
        _CONVERSATION_ID,
        _USER_ID,
        Field("state", "string", "A name from the activity-state registry."),
        Field("ttl_s", "integer", "Seconds to show the indicator without a renewal.", minimum=0),
    ),
)

PRESENCE = Payload(
    name="chat.presence.changed",
    description=(
        "A participant's own sockets came up or all went away. Only flips "
        "travel. The durable answer is online/last_seen_at on every "
        "participant in the conversation body over REST."
    ),
    fields=(
        _CONVERSATION_ID,
        _USER_ID,
        Field("online", "boolean", "Whether that participant has a live socket."),
        Field(
            "last_seen_at", "string",
            "Last evidence of life. Null only when a direct caller of "
            "presence.announce() passes none; the socket lifecycle always sends a time.",
            nullable=True, format=DATE_TIME,
        ),
        Field(
            "online_until", "string",
            "Lease deadline that makes online:true self-limiting: past it, "
            "treat the participant as offline without waiting for a frame. "
            "On an offline flip it is the moment of going away. Null only "
            "when a direct caller of presence.announce() passes none.",
            nullable=True, format=DATE_TIME,
        ),
    ),
)

INBOX = Payload(
    name="chat.inbox",
    description=(
        "Something was written in a conversation this user takes part in: "
        "a new message, an edit or a delete. Recoverable by re-listing "
        "conversations over REST."
    ),
    fields=(
        _CONVERSATION_ID,
        Field(
            "conversation_kind", "string", "The thread's kind.",
            enum_source="stapel_chat.models:ConversationKind",
        ),
        Field(
            "last_seq", "integer",
            "The conversation's revision counter after this write (the "
            "highest rev_seq), not the newest message's seq.",
            minimum=0,
        ),
        Field("message", "object", "The message as the conversation stream carries it.", ref="message"),
    ),
)

CLEARED = Payload(
    name="chat.conversation.cleared",
    description=(
        "This user cleared their own history of a thread. Sent to their own "
        "inbox stream only, so their other tabs drop bubbles at or before "
        "cleared_at; the counterpart is never told."
    ),
    fields=(
        _CONVERSATION_ID,
        _USER_ID,
        Field("cleared_at", "string", "The new floor of this reader's history.", nullable=True, format=DATE_TIME),
    ),
)

ROOM_UPDATED = Payload(
    name="chat.room.updated",
    description=(
        "A room's card changed: renamed, described, closed or reopened, "
        "hidden from or returned to the default list, pinned or unpinned. "
        "Carried on the room's own stream (chat.room.updated) and on each "
        "reader's inbox (chat.inbox.room_updated). The durable answer is the "
        "conversation over REST; a close or reopen also leaves a system line "
        "in the history."
    ),
    fields=(
        _CONVERSATION_ID,
        Field("title", "string", "The room's title."),
        Field("description", "string", "What the room is for; may be empty."),
        Field(
            "state", "string",
            "open, or closed: read-only for everyone (send, edit and delete "
            "are refused with room_closed).",
            enum_source="stapel_chat.models:RoomState",
        ),
        Field("hidden", "boolean", "Off the default conversation list (still readable by id)."),
        Field("pinned", "boolean", "A list pins it first (GET /conversations?pinned=true)."),
        Field(
            "changed", "array", "Which of the fields above this update changed.",
            items={"type": "string", "enum": ["description", "hidden", "pinned", "state", "title"]},
        ),
    ),
)
INBOX_ROOM_UPDATED = dataclasses.replace(
    ROOM_UPDATED,
    name="chat.inbox.room_updated",
    description=(
        "The inbox copy of chat.room.updated: a room this user reads changed "
        "its card, so the list row redraws (or, hidden, leaves the default "
        "list) without a refetch."
    ),
)
SEND_ERROR = Payload(
    name="error (answering send)",
    description=(
        "The substrate's error payload plus the client_msg_id of the send it "
        "refuses, so a client can match the refusal to its outbox entry. "
        "Only errors chat raises for a send carry it; an unauthorized error "
        "from the substrate's re-authorization does not."
    ),
    fields=(
        Field("code", "string", "Machine code; see errors."),
        Field("message", "string", "Log half; never shown to a person."),
        Field(
            "client_msg_id", "string",
            "The refused frame's client_msg_id, echoed exactly as sent "
            "(stringified); null when the send carried none.",
            nullable=True,
        ),
    ),
)


# ── client → server ──────────────────────────────────────────────────────

SEND = Payload(
    name="send",
    description=(
        "Post a message. No direct acknowledgement: the committed row comes "
        "back as a live frame to every subscriber, sender included, carrying "
        "client_msg_id. A refusal answers an error frame."
    ),
    strict=False,
    fields=(
        Field("body", "string", "Text; trimmed. Needs a body or an attachment.", nullable=True, required=False),
        Field(
            "attachments", "array",
            "Attachment inputs, as REST's SendMessageRequest takes them.",
            nullable=True, required=False,
            items=attachment_input_schema(openapi=False),
        ),
        Field("reply_to", "string", "Message id in this thread to quote.", nullable=True, format=UUID, required=False),
        Field(
            "client_msg_id", "string",
            "Idempotency key: a retry with the same key returns the first "
            "row instead of posting a second.",
            nullable=True, required=False,
        ),
        Field(
            "mention_ids", "array",
            "Users this message mentions (≤50), as REST's mention_ids: "
            "readers among them are notified when the deployment enabled "
            "mention notifications.",
            nullable=True, required=False, items={"type": "string"},
        ),
    ),
)

EDIT = Payload(
    name="edit",
    description="Replace a message's body. Author only.",
    strict=False,
    fields=(
        Field("message_id", "string", "Message to edit.", format=UUID),
        Field("body", "string", "New non-empty body; trimmed."),
    ),
)

DELETE = Payload(
    name="delete",
    description="Delete a message, leaving a tombstone. Author only.",
    strict=False,
    fields=(Field("message_id", "string", "Message to delete.", format=UUID),),
)

READ = Payload(
    name="read",
    description="Move the caller's read marker up to upto_seq, or to the thread's last_seq if that is lower. A number below the stored marker is ignored.",
    strict=False,
    fields=(
        Field(
            "upto_seq", "integer",
            "Message seq (payload seq, not the envelope seq). Absent means 0, which moves nothing.",
            minimum=0, required=False,
        ),
    ),
)

DELIVERED = Payload(
    name="delivered",
    description="Move the caller's delivery marker up to upto_seq, or to the thread's last_seq if that is lower. A number below the stored marker is ignored.",
    strict=False,
    fields=(
        Field(
            "upto_seq", "integer",
            "Message seq. Absent means 0, which moves nothing.",
            minimum=0, required=False,
        ),
    ),
)

ACTIVITY_FRAME = Payload(
    name="activity",
    description="Announce an activity state; re-send no faster than its ttl_s.",
    strict=False,
    fields=(Field("state", "string", "A name from the activity-state registry."),),
)

VIEWING_FRAME = Payload(
    name="viewing",
    description=(
        "Whether this thread is on the caller's screen: tab visible and "
        "focused, or app in the foreground on this thread. active:true holds "
        "back the caller's own direct-message push for viewing_lease_s "
        "seconds (REST capabilities; 0 = the signal changes nothing here); "
        "repeat it every ~4 seconds while it stays true. active:false ends it "
        "at once, and a client MUST send it when it leaves the thread, when "
        "the tab or app is hidden or backgrounded, when the device locks, and "
        "before it closes the socket. The socket closing ends it too. Only "
        "this connection's signal is ended: another device keeps its own. "
        "Nobody else is told. A client that never sends it always gets the "
        "push."
    ),
    strict=False,
    fields=(
        Field("active", "boolean", "true: on screen now; false: no longer."),
    ),
)

#: Client frame type -> payload, for the frames chat adds to the substrate's.
CLIENT_PAYLOADS: dict[str, Payload] = {
    "send": SEND,
    "edit": EDIT,
    "delete": DELETE,
    "read": READ,
    "delivered": DELIVERED,
    "activity": ACTIVITY_FRAME,
    "viewing": VIEWING_FRAME,
}

#: What each substrate close code means on a chat socket, keyed by the
#: substrate's own name for it (stapel_realtime.close_codes.CLOSE_CODE_NAMES).
CLOSE_MEANINGS: dict[str, str] = {
    "protocol_error": "Repeated frames that are not v1 envelopes.",
    "unauthenticated": (
        "No valid credential at the handshake, or the token expired on an "
        "open socket. Not terminal: refresh the token and reconnect."
    ),
    "forbidden": (
        "Not a participant of this conversation (or, for a room, no longer a "
        "member of its scope), at connect or on a re-check; also a "
        "cookie handshake from an origin not on the allowlist."
    ),
    "stream_unknown": "The URL does not name a conversation this socket can serve.",
    "heartbeat_timeout": "No pong within the heartbeat window.",
    "revoked": "Membership ended while connected; preceded by a kick frame naming why.",
    "overflow": "The client read too slowly and the per-socket send queue overflowed.",
    "data_home_unavailable": "The tenant's data home could not be resolved.",
    "unanswered": (
        "A question about an open socket got no answer (a later stapel-realtime "
        "with SESSION_RECHECK). Not terminal: reconnect with a growing random delay."
    ),
}

#: Codes newer than the oldest stapel-realtime this package runs with, by name.
#: They are listed in the artifact whichever version renders it.
NEWER_CLOSE_CODES: dict[str, int] = {"unanswered": 4504}

#: Explanation of the two sequences, rendered into the artifact.
SEQUENCES = {
    "envelope_seq": (
        "Present on journal frames (replay, live) only. It is the message's "
        "rev_seq: the conversation's revision journal position, bumped by "
        "every post, edit and delete. It is the resume cursor: send the "
        "highest one held as hello.last_seq."
    ),
    "payload_seq": (
        "message.seq: the message's immutable place in the thread. Sort by "
        "it; read/delivered markers and upto_seq are in this sequence."
    ),
    "server_seq": (
        "welcome.server_seq on the conversation socket is the conversation's "
        "revision counter: the highest envelope seq persisted."
    ),
    "client_loop": (
        "Upsert by message_id, order by payload seq, remember envelope seq "
        "as the cursor. A signal never carries seq."
    ),
}


__all__ = [
    "ACTIVITY",
    "CLEARED",
    "CLIENT_PAYLOADS",
    "CLOSE_MEANINGS",
    "DELIVERED_RECEIPT",
    "Field",
    "INBOX",
    "INBOX_ROOM_UPDATED",
    "MESSAGE",
    "PRESENCE",
    "Payload",
    "READ_RECEIPT",
    "REPLY_PREVIEW",
    "ROOM_UPDATED",
    "SEND_ERROR",
    "SEQUENCES",
]
