"""The two chat sockets. Realtime is the path, not an option on it.

Until 0.3.0 this file was chat's *own* WebSocket implementation — its own
frame shapes, its own close codes, its own resume loop. ``stapel-realtime``
generalized exactly that protocol into a substrate, and its module map names
chat as one of the three duplicate implementations it exists to end. So this
file no longer implements a socket; it implements the two hooks a resumable
stream needs, plus the frames chat adds on top.

Two consumers, one per stream (:mod:`stapel_chat.realtime`):

* :class:`ChatConsumer` — ``chat:conv:<id>``. Resumable, and the canonical
  place a message is both sent and received. Replay is anchored on
  ``rev_seq``, so an edit or a delete that happened while the client was away
  arrives in the catch-up like any other change.
* :class:`ChatInboxConsumer` — ``chat:user:<id>``. Ephemeral. It exists
  because a conversation *list* that has no socket is a conversation list
  that polls, and a chat which polls its inbox is a polling chat however live
  the open thread is.

**Frame sequence is not message sequence.** The envelope's ``seq`` is the
journal cursor (``rev_seq``); the payload's ``seq`` is the message's position
in the thread. A client upserts by ``message_id``, orders by the payload's
``seq``, and remembers the envelope's ``seq`` as its resume cursor. Getting
this backwards makes edits reorder the thread.

Writes over the socket
----------------------
The substrate's default posture is that writes go over REST. Chat is the
documented exception and it is a deliberate one: the owner's ruling is that a
chat client gets a full WebSocket, and a compose box whose Enter key takes a
different transport than the messages it produces is the seam where "realtime
was built" stops being true. Every write frame here goes through the same
service layer the REST view calls — one validation path, one emit, one
fan-out — and carries a ``client_msg_id`` so a retry after a dropped socket
is idempotent rather than a duplicate bubble.

Channels is an optional extra of ``stapel-realtime``. Importing this module
without it raises a clear ImportError; it is never imported at app-ready time.
"""
from __future__ import annotations

import logging

try:
    from channels.db import database_sync_to_async
except ImportError as exc:  # pragma: no cover - exercised via optional-dep test
    raise ImportError(
        "stapel_chat.consumers requires the optional 'channels' dependency. "
        "Install it with:\n    pip install 'stapel-chat[realtime]'"
    ) from exc

from stapel_realtime import envelope as wire
from stapel_realtime.consumers import (
    EphemeralStreamConsumer,
    JournalRow,
    ResumableStreamConsumer,
)

from . import wire as chat_wire
from .realtime import (
    CONVERSATION,
    INBOX,
    conversation_stream,
    message_payload,
    user_stream,
)

logger = logging.getLogger(__name__)

# ── client → server frame types chat adds to the substrate's three ───────

SEND = "send"
EDIT = "edit"
DELETE = "delete"
READ = "read"
DELIVERED = "delivered"
ACTIVITY = "activity"
VIEWING = "viewing"

#: ``error`` codes this module emits, on top of the substrate's.
ERROR_EMPTY = "empty"
ERROR_TOO_LONG = "too_long"
ERROR_ATTACHMENTS_DISABLED = "attachments_disabled"
ERROR_INVALID_ATTACHMENT = "invalid_attachment"
ERROR_ATTACHMENT_NOT_OWNED = "attachment_not_owned"
ERROR_UNKNOWN_ATTACHMENT_TYPE = "unknown_attachment_type"
ERROR_INVALID_REPLY = "invalid_reply"
ERROR_NOT_FOUND = "not_found"
ERROR_NOT_AUTHOR = "not_author"
ERROR_NOT_EDITABLE = "not_editable"
ERROR_DELETED = "deleted"
ERROR_UNKNOWN_ACTIVITY = "unknown_activity"
# A send refused because a block stands between the two parties. The frame
# carries no reason and no direction — the socket is the path a blocked sender
# actually uses, and a wire code that named the block would announce it.
ERROR_SEND_REFUSED = "send_refused"
# The sender shares no active workspace with the other person, or no longer
# belongs to the group (stapel_chat.cutoff). Names nobody.
ERROR_WORKSPACE_BOUNDARY = "workspace_boundary"
# The conversation's kind is not in CHAT_KINDS: its history is read-only.
ERROR_KIND_DISABLED = "kind_disabled"
# The block store is configured and could not be asked. Distinct from
# `send_refused` on purpose: a client may retry this one, and must not show
# the sender anything that reads as a rejection by the other party.
ERROR_UNAVAILABLE = "unavailable"
# The sender reads this room but its write_capability is not theirs.
ERROR_WRITE_FORBIDDEN = "write_forbidden"
# The room is closed: read-only for everyone.
ERROR_ROOM_CLOSED = "room_closed"
# The message was hidden by moderation: its author may not edit it.
ERROR_HIDDEN = "hidden"


# ── frame field validation ──────────────────────────────────────────────


class BadField(ValueError):
    """A write frame's field has the wrong type or shape.

    Raised before any service is called and answered as an ``error`` frame
    with ``bad_envelope``: a malformed field used to escape ``receive_json``
    as AttributeError/TypeError/ValidationError and kill the socket without
    telling the client why.
    """


def _text(payload: dict, key: str) -> str:
    value = payload.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise BadField(f"'{key}' must be a string")
    return value.strip()


def _mention_ids(payload: dict) -> list:
    value = payload.get("mention_ids")
    if value in (None, ""):
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise BadField("'mention_ids' must be a list of user id strings")
    return value[:50]


def _uuid(payload: dict, key: str, *, required: bool):
    import uuid

    value = payload.get(key)
    if value in (None, ""):
        if required:
            raise BadField(f"'{key}' is required")
        return None
    if not isinstance(value, str):
        raise BadField(f"'{key}' must be a UUID string")
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise BadField(f"'{key}' must be a UUID string") from exc


def _echoed_client_msg_id(payload: dict) -> str | None:
    """A send's ``client_msg_id`` exactly as the client sent it, for the error
    that refuses it. Never raises: the error frame must go out even when the
    key itself was the malformed field."""
    value = payload.get("client_msg_id")
    if not value:  # the same falsy test the send itself applies
        return None
    return value if isinstance(value, str) else str(value)


def _attachment_list(payload: dict) -> list:
    value = payload.get("attachments")
    if value is None:
        return []
    if not isinstance(value, list):
        raise BadField("'attachments' must be a list")
    return value


# ── sync helpers (each runs in a thread) ────────────────────────────────


def _is_participant(conversation_id, user_id, scope=None) -> bool:
    """Whether the socket is admitted: :mod:`stapel_chat.gate`, the questions
    REST asks, with the handshake (``scope``) as the request.

    A scope provider that cannot answer about a room refuses. An access policy,
    a scope filter or a membership question with no answer RAISES: on connect
    that refuses the socket, and on the substrate's periodic re-check it closes
    1011 — retryable — rather than 4403, which would tell the client its rights
    were withdrawn when in fact the host could not be asked.
    """
    from django.contrib.auth import get_user_model
    from django.core.exceptions import ValidationError

    from . import cutoff, gate, services
    from .access import AccessUnavailable
    from .models import Conversation

    try:
        conv = Conversation.objects.filter(pk=conversation_id).first()
        user = get_user_model().objects.filter(pk=user_id).first()
    except (ValidationError, ValueError):
        return False
    if conv is None or user is None:
        return False
    try:
        row = gate.reader(conv, user)
    except AccessUnavailable:
        raise
    except Exception:  # NotScopeMember, or the provider could not answer
        return False
    if row is None or not gate.in_scope(conv, gate.handshake_request(scope, user)):
        return False
    if services.is_room(conv) or cutoff.cut_of(row, conv) is None:
        # Whoever falls outside a group later is cut and disconnected by the
        # next thing sent here, before it goes out.
        return True
    # Raises when nobody can say, which closes retryable.
    cutoff.lift(user_id, conv.pk)
    row.refresh_from_db(fields=["cut_seq"])
    return row.cut_seq is None


def _server_seq(conversation_id) -> int:
    from .models import Conversation

    row = Conversation.objects.filter(pk=conversation_id).values("last_seq").first()
    return row["last_seq"] if row else 0


def _replay(conversation_id, after_seq: int, limit: int, user_id=None) -> list:
    from . import services

    bounds = (
        services.bounds_of(conversation_id, user_id) if user_id is not None else {}
    )
    from .attachments import resolve_messages

    rows = list(
        services.journal_rows(
            conversation_id=conversation_id,
            after_seq=after_seq,
            limit=limit,
            **bounds,
        )
    )
    # A replay can reach back past any signed link's lifetime, so its URLs
    # are resolved now, for the whole batch at once.
    resolved = resolve_messages(rows)
    return [
        JournalRow(
            seq=m.rev_seq,
            payload=message_payload(
                m, m.conversation, attachments=resolved[str(m.pk)], **bounds,
            ),
        )
        for m in rows
    ]


def _conversation_and_user(conversation_id, user_id):
    from django.contrib.auth import get_user_model

    from .models import Conversation

    conv = Conversation.objects.filter(pk=conversation_id).first()
    user = get_user_model().objects.filter(pk=user_id).first()
    return conv, user


def _do_send(conversation_id, user_id, payload: dict) -> dict | None:
    """Persist an inbound ``send``. Returns an error dict, or None on success
    (the on-commit fan-out delivers the frame to every subscriber, sender
    included — there is no separate echo to keep in step)."""
    from . import services
    from .access import AccessUnavailable
    from .attachments import (
        AttachmentCheckUnavailable,
        AttachmentNotOwned,
        InvalidAttachment,
        UnknownAttachmentType,
    )
    from .conf import chat_settings
    from .models import Message, MessageKind

    body = _text(payload, "body")
    attachments = _attachment_list(payload)
    reply_to_id = _uuid(payload, "reply_to", required=False)
    if not body and not attachments:
        return {"code": ERROR_EMPTY, "message": "message needs a body or an attachment"}
    if attachments and not chat_settings.ATTACHMENTS:
        return {
            "code": ERROR_ATTACHMENTS_DISABLED,
            "message": "attachments are disabled",
        }
    if len(body) > chat_settings.MAX_BODY_LENGTH:
        return {"code": ERROR_TOO_LONG, "message": "message body too long"}

    conv, sender = _conversation_and_user(conversation_id, user_id)
    if conv is None or sender is None:
        return {"code": ERROR_NOT_FOUND, "message": "conversation not found"}

    reply_to = None
    if reply_to_id:
        reply_to = Message.objects.filter(
            pk=reply_to_id, conversation_id=conversation_id
        ).first()
        if reply_to is None:
            return {
                "code": ERROR_INVALID_REPLY,
                "message": "reply target not in thread",
            }
    try:
        services.post_message(
            conversation=conv,
            sender=sender,
            body=body,
            attachments=list(attachments),
            reply_to=reply_to,
            kind=MessageKind.TEXT,
            client_msg_id=str(payload.get("client_msg_id") or ""),
            mention_ids=_mention_ids(payload),
        )
    except services.BoundaryRefused:
        return {"code": ERROR_WORKSPACE_BOUNDARY, "message": "no shared workspace"}
    except services.KindDisabled:
        return {"code": ERROR_KIND_DISABLED, "message": "this kind is read-only"}
    except services.SendRefused:
        return {"code": ERROR_SEND_REFUSED, "message": "message not sent"}
    except services.BlockCheckUnavailable:
        return {"code": ERROR_UNAVAILABLE, "message": "try again shortly"}
    except AccessUnavailable:
        return {"code": ERROR_UNAVAILABLE, "message": "try again shortly"}
    except services.NotScopeMember:
        return {"code": wire.ERROR_UNAUTHORIZED, "message": "no longer authorized"}
    except services.WriteForbidden:
        return {"code": ERROR_WRITE_FORBIDDEN, "message": "you may not post here"}
    except services.RoomClosed:
        return {"code": ERROR_ROOM_CLOSED, "message": "this room is closed"}
    except UnknownAttachmentType as exc:
        return {
            "code": ERROR_UNKNOWN_ATTACHMENT_TYPE,
            "message": f"unknown attachment type {exc}",
        }
    except InvalidAttachment as exc:
        return {"code": ERROR_INVALID_ATTACHMENT, "message": str(exc)}
    except AttachmentCheckUnavailable:
        return {"code": ERROR_UNAVAILABLE, "message": "try again shortly"}
    except AttachmentNotOwned as exc:
        return {
            "code": ERROR_ATTACHMENT_NOT_OWNED,
            "message": f"attachment {exc.index} is not yours to share",
        }
    return None


def _do_edit(conversation_id, user_id, payload: dict) -> dict | None:
    from . import services
    from .conf import chat_settings
    from .models import Message

    body = _text(payload, "body")
    message_id = _uuid(payload, "message_id", required=True)
    if not body:
        return {"code": ERROR_EMPTY, "message": "an edited message needs a body"}
    if len(body) > chat_settings.MAX_BODY_LENGTH:
        return {"code": ERROR_TOO_LONG, "message": "message body too long"}
    msg = Message.objects.filter(
        pk=message_id, conversation_id=conversation_id
    ).first()
    if msg is None:
        return {"code": ERROR_NOT_FOUND, "message": "message not found"}
    _, editor = _conversation_and_user(conversation_id, user_id)
    try:
        services.edit_message(message=msg, editor=editor, body=body)
    except services.NotAuthor:
        return {"code": ERROR_NOT_AUTHOR, "message": "only the author may edit"}
    except services.WriteForbidden:
        return {"code": ERROR_WRITE_FORBIDDEN, "message": "you may not post here"}
    except services.RoomClosed:
        return {"code": ERROR_ROOM_CLOSED, "message": "this room is closed"}
    except services.MessageHidden:
        return {"code": ERROR_HIDDEN, "message": "this message was hidden"}
    except services.MessageGone:
        return {"code": ERROR_DELETED, "message": "this message has been deleted"}
    except services.NotEditable as exc:
        return {"code": ERROR_NOT_EDITABLE, "message": str(exc)}
    except services.BoundaryRefused:
        return {"code": ERROR_WORKSPACE_BOUNDARY, "message": "no shared workspace"}
    except services.KindDisabled:
        return {"code": ERROR_KIND_DISABLED, "message": "this kind is read-only"}
    except services.SendRefused:
        return {"code": ERROR_SEND_REFUSED, "message": "message not sent"}
    except services.BlockCheckUnavailable:
        return {"code": ERROR_UNAVAILABLE, "message": "try again shortly"}
    return None


def _do_delete(conversation_id, user_id, payload: dict) -> dict | None:
    from . import services
    from .models import Message

    msg = Message.objects.filter(
        pk=_uuid(payload, "message_id", required=True),
        conversation_id=conversation_id,
    ).first()
    if msg is None:
        return {"code": ERROR_NOT_FOUND, "message": "message not found"}
    _, actor = _conversation_and_user(conversation_id, user_id)
    try:
        services.delete_message(message=msg, actor=actor)
    except services.NotAuthor:
        return {"code": ERROR_NOT_AUTHOR, "message": "only the author may delete"}
    except services.BoundaryRefused:
        return {"code": ERROR_WORKSPACE_BOUNDARY, "message": "no shared workspace"}
    except services.KindDisabled:
        return {"code": ERROR_KIND_DISABLED, "message": "this kind is read-only"}
    except services.WorkspaceCheckUnavailable:
        return {"code": ERROR_UNAVAILABLE, "message": "try again shortly"}
    except services.RoomClosed:
        return {"code": ERROR_ROOM_CLOSED, "message": "this room is closed"}
    return None


def _do_marker(conversation_id, user_id, payload: dict, *, read: bool) -> dict | None:
    from . import services

    try:
        upto = max(0, int(payload.get("upto_seq") or 0))
    except (TypeError, ValueError, OverflowError):
        return {"code": wire.ERROR_BAD_ENVELOPE, "message": "'upto_seq' must be an int"}
    conv, user = _conversation_and_user(conversation_id, user_id)
    if conv is None or user is None:
        return {"code": ERROR_NOT_FOUND, "message": "conversation not found"}
    if read:
        services.mark_read(conversation=conv, user=user, upto_seq=upto)
    else:
        services.mark_delivered(conversation=conv, user=user, upto_seq=upto)
    return None


def _do_activity(conversation_id, user_id, payload: dict) -> dict | None:
    from . import services
    from .activity import UnknownActivityState

    conv, user = _conversation_and_user(conversation_id, user_id)
    if conv is None or user is None:
        return {"code": ERROR_NOT_FOUND, "message": "conversation not found"}
    try:
        services.announce_activity(
            conversation=conv, user=user, state=str(payload.get("state") or "")
        )
    except UnknownActivityState as exc:
        return {
            "code": ERROR_UNKNOWN_ACTIVITY,
            "message": f"unknown activity state {exc}",
        }
    return None


def _do_viewing(conversation_id, user_id, payload: dict, *, session_id) -> dict | None:
    """The thread is, or is no longer, on this client's screen."""
    from . import presence

    active = payload.get("active")
    if not isinstance(active, bool):
        raise BadField("'active' must be a boolean")
    if active:
        presence.start_viewing(user_id, conversation_id, session_id)
    else:
        presence.stop_viewing(user_id, conversation_id, session_id)
    return None


def _viewing_ended(user_id, conversation_id, session_id) -> None:
    from . import presence

    presence.stop_viewing(user_id, conversation_id, session_id)


def _presence_connect(user_id) -> None:
    from . import presence

    presence.on_connect(user_id)


def _presence_disconnect(user_id) -> None:
    from . import presence

    presence.on_disconnect(user_id)


def _presence_touch(user_id) -> None:
    from . import presence

    presence.touch(user_id)


# ── consumers ────────────────────────────────────────────────────────────


class PresenceMixin:
    """Turns a live socket into a fact about its user.

    Both chat sockets count — the thread and the inbox alike — because either
    one open is a person reachable. Presence is per USER, so two tabs on two
    threads are one online person and closing one of them changes nothing.

    Three events feed it:

    * **connect**, after the substrate accepted (``self.group`` is set only on
      the accepted path, which is what distinguishes it from the four early
      returns that close instead);
    * **disconnect**, unconditionally — including the closes the substrate
      makes on its own (heartbeat timeout, expired token), which is exactly
      when a peer most needs to stop being told somebody is there;
    * **every inbound frame**, as evidence of life. That includes the
      heartbeat's ``pong``, which is the cheapest liveness signal there is,
      so the lease renews without the client having to do anything. The
      in-process guard below keeps a pong from costing a thread hop, and
      :func:`presence.touch` keeps it from costing a write.

    A presence failure never touches the socket: the thread is the product and
    a header is not worth a disconnect.
    """

    #: Least seconds between two touches from THIS socket. A cheap local
    #: guard in front of the database-level throttle in `presence.touch` —
    #: the point is to skip the thread hop, not to be the authority.
    presence_touch_interval_s = 15.0

    async def connect(self):
        self._presence_touched_at = 0.0
        self._presence_counted = False
        await super().connect()
        if getattr(self, "group", None) is None:
            return  # closed before accept — nobody connected
        user_id = self._user_id()
        if user_id is None:
            return
        self._presence_counted = True
        try:
            await database_sync_to_async(_presence_connect)(user_id)
        except Exception:  # noqa: BLE001 — presence never closes a socket
            logger.warning("chat: presence connect failed", exc_info=True)

    async def disconnect(self, code):
        await super().disconnect(code)
        # Only decrement what was counted: an unaccepted socket never
        # incremented, and decrementing it would strand the user offline
        # while a real tab of theirs is open.
        if not getattr(self, "_presence_counted", False):
            return
        self._presence_counted = False
        user_id = self._user_id()
        if user_id is None:
            return
        try:
            await database_sync_to_async(_presence_disconnect)(user_id)
        except Exception:  # noqa: BLE001
            logger.warning("chat: presence disconnect failed", exc_info=True)

    async def receive_json(self, content, **kwargs):
        await self._presence_evidence()
        await super().receive_json(content, **kwargs)

    async def _presence_evidence(self) -> None:
        import time

        if not getattr(self, "_presence_counted", False):
            return
        now = time.monotonic()
        if now - getattr(self, "_presence_touched_at", 0.0) < (
            self.presence_touch_interval_s
        ):
            return
        self._presence_touched_at = now
        user_id = self._user_id()
        if user_id is None:
            return
        try:
            await database_sync_to_async(_presence_touch)(user_id)
        except Exception:  # noqa: BLE001
            logger.warning("chat: presence touch failed", exc_info=True)


class ChatConsumer(PresenceMixin, ResumableStreamConsumer):
    """One socket ↔ one conversation, resumable by ``rev_seq``.

    The substrate owns authentication, the envelope, the heartbeat, backpressure
    and revoke-to-kick. This class supplies the two journal hooks, the
    participation gate, and chat's own client frames.
    """

    module = "chat"
    scope_type = "conv"
    #: This socket's name in ``docs/wire.json``.
    stream_family = CONVERSATION
    stream_key_kwarg = "conversation_id"
    #: Every write re-asks membership uncached: a participant removed by any
    #: path is refused at the next frame, not at the next reconnect.
    #: ``viewing`` writes nothing anybody else can see, so it is not one.
    reauthorize_frames = frozenset({SEND, EDIT, DELETE, READ, DELIVERED, ACTIVITY})

    async def __call__(self, scope, receive, send):
        # Not in ``disconnect``: a consumer that dies of an error or is
        # cancelled never gets one.
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._end_viewing()

    async def close(self, *args, **kwargs):
        # The peer of a server-side close may never answer it.
        try:
            await super().close(*args, **kwargs)
        finally:
            await self._end_viewing()

    async def _end_viewing(self) -> None:
        """Drop THIS connection's lease; safe to repeat."""
        if getattr(self, "_viewing", False):
            await database_sync_to_async(_viewing_ended)(
                self._user_id(), self.conversation_id, self.channel_name
            )

    async def get_stream_key(self) -> str:
        kwargs = (self.scope.get("url_route") or {}).get("kwargs") or {}
        self.conversation_id = str(kwargs["conversation_id"])
        return conversation_stream(self.conversation_id)

    async def authorize(self, scope, stream_key) -> bool:
        """A user may watch a conversation iff they are a participant of it
        and the host's scope provider admits them (:mod:`stapel_chat.gate`).

        Not ``WorkspaceCapability``: a chat thread's read right is membership
        of that thread, not a capability in a workspace — a support customer
        typically holds no mandate anywhere and must still read their own
        ticket.
        """
        user_id = self._user_id()
        if user_id is None:
            return False
        return await database_sync_to_async(_is_participant)(
            self.conversation_id, user_id, scope
        )

    # ── journal hooks ────────────────────────────────────────────────────

    async def get_server_seq(self) -> int:
        return await database_sync_to_async(_server_seq)(self.conversation_id)

    async def get_replay_rows(self, after_seq: int, limit: int):
        # The catch-up is served to ONE subscriber, so it is bounded by that
        # subscriber's own cleared mark — a rule applied to the REST history
        # and not to the replay is a rule with a socket-shaped hole in it.
        return await database_sync_to_async(_replay)(
            self.conversation_id, after_seq, limit, self._user_id()
        )

    # ── chat's write frames ──────────────────────────────────────────────

    def frame_handlers(self):
        handlers = super().frame_handlers()
        handlers.update(
            {
                SEND: self.on_send,
                EDIT: self.on_edit,
                DELETE: self.on_delete,
                READ: self.on_read,
                DELIVERED: self.on_delivered,
                ACTIVITY: self.on_activity,
                VIEWING: self.on_viewing,
            }
        )
        return handlers

    async def _run(self, func, frame):
        try:
            err = await database_sync_to_async(func)(
                self.conversation_id, self._user_id(), frame.payload
            )
        except BadField as exc:
            err = {"code": wire.ERROR_BAD_ENVELOPE, "message": str(exc)}
        if not err:
            return
        if frame.type == SEND:
            # Echo the refused send's key so the client can match the error
            # to the outbox entry it belongs to.
            await self.send_frame(
                wire.ERROR,
                chat_wire.SEND_ERROR.build(
                    code=err["code"],
                    message=err["message"],
                    client_msg_id=_echoed_client_msg_id(frame.payload),
                ),
            )
            return
        await self._error(err["code"], err["message"])

    async def on_send(self, frame):
        await self._run(_do_send, frame)

    async def on_edit(self, frame):
        await self._run(_do_edit, frame)

    async def on_delete(self, frame):
        await self._run(_do_delete, frame)

    async def on_read(self, frame):
        await self._run(
            lambda c, u, p: _do_marker(c, u, p, read=True), frame
        )

    async def on_delivered(self, frame):
        await self._run(
            lambda c, u, p: _do_marker(c, u, p, read=False), frame
        )

    async def on_activity(self, frame):
        await self._run(_do_activity, frame)

    async def on_viewing(self, frame):
        # Set first and never unset: the end of the connection must clear
        # whatever this frame managed to write.
        self._viewing = True
        await self._run(
            lambda c, u, p: _do_viewing(c, u, p, session_id=self.channel_name), frame
        )


class ChatInboxConsumer(PresenceMixin, EphemeralStreamConsumer):
    """One socket ↔ one user's inbox. Read-only, ephemeral.

    Everything it carries — a new message in some thread, an unread count that
    moved — is recoverable by listing conversations over REST, which is
    exactly the substrate's condition for a fact being allowed to travel as a
    Signal. It exists so that recovery is not the *normal* path: without it a
    conversation list has no socket, and a list with no socket refreshes on a
    timer forever no matter how live the open thread is.
    """

    module = "chat"
    scope_type = "user"
    #: This socket's name in ``docs/wire.json``.
    stream_family = INBOX
    stream_key_kwarg = "user_id"

    async def get_stream_key(self) -> str:
        return user_stream(self._user_id())

    async def authorize(self, scope, stream_key) -> bool:
        """You may watch exactly one inbox: your own.

        The stream key is derived from the authenticated scope rather than
        read from the URL, so there is no id to tamper with — the route
        carries no user segment at all.
        """
        return self._user_id() is not None


__all__ = [
    "ACTIVITY",
    "ChatConsumer",
    "PresenceMixin",
    "ChatInboxConsumer",
    "DELETE",
    "DELIVERED",
    "EDIT",
    "READ",
    "SEND",
    "VIEWING",
]
