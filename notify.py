"""Notifications chat asks for — mentions, replies, direct messages, new topics.

General chatter in groups, rooms and support stays quiet: a message notifies
only the people it names (``mention_ids``), the author of the message it
replies to, and — for a topic a manager opens — the audience the host's scope
provider names. With ``DIRECT_MESSAGE_PUSH`` on, every message in a DIRECT
thread also notifies the other person, unless they have it on screen. Every
recipient is filtered through the conversation's readers at send time (room
access policy included), the sender never notifies themselves, and a message
that is hidden by the time the commit lands notifies nobody.

Each kind is off until the deployment names a notification type for it
(``STAPEL_CHAT["NOTIFICATION_TYPES"]``); ``request_notification`` publishes
the request and never raises, so a missing notifications service costs a log
line, not a send.

Every request carries ``push_url`` (``PUSH_URL_BUILDER``), which
stapel-notifications ships to the device as ``data.url``.
"""
from __future__ import annotations

import inspect
import logging
import re

from django.db import transaction
from django.utils.functional import Promise

logger = logging.getLogger(__name__)

KIND_MENTION = "mention"
KIND_REPLY = "reply"
KIND_NEW_TOPIC = "new_topic"
KIND_DIRECT_MESSAGE = "direct_message"
KINDS = (KIND_MENTION, KIND_REPLY, KIND_NEW_TOPIC, KIND_DIRECT_MESSAGE)

#: The most people one message may name.
MAX_MENTIONS = 50

#: Characters of the body carried as the ``preview`` variable.
PREVIEW_CHARS = 140


def notification_type(kind: str) -> str:
    from .conf import chat_settings

    return str((chat_settings.NOTIFICATION_TYPES or {}).get(kind) or "").strip()


def direct_message_push_enabled() -> bool:
    """The axis is on AND a notification type is named for it."""
    from .conf import chat_settings

    return bool(chat_settings.DIRECT_MESSAGE_PUSH) and bool(
        notification_type(KIND_DIRECT_MESSAGE)
    )


def default_push_url(*, kind: str, conversation, message=None) -> str:
    """``/chat/<conversation id>``, plus ``?message=<id>`` for a message.
    Relative: the client, or ``PUSH_WEB_BASE_URL``, supplies the origin."""
    url = f"/chat/{conversation.pk}"
    return f"{url}?message={message.pk}" if message is not None else url


def _link_variables(kind: str, conversation, message=None) -> dict:
    """What every chat notification says about where it leads.

    ``object_type`` / ``object_id`` are stapel-notifications' reserved request
    metadata: they land on the inbox item."""
    from .conf import chat_settings

    variables = {
        "conversation_id": str(conversation.pk),
        "object_type": "conversation",
        "object_id": str(conversation.pk),
    }
    try:
        builder = chat_settings.PUSH_URL_BUILDER
        # No builder is the opt-out: the type's own ``link`` applies.
        url = builder(
            kind=kind, conversation=conversation, message=message
        ) if builder else ""
        if inspect.iscoroutine(url):
            url.close()
        if not isinstance(url, (str, Promise, type(None))):
            raise TypeError(f"expected a string, got {type(url).__name__}")
    except Exception:  # noqa: BLE001 — a link is never worth the notification
        logger.warning("stapel_chat: PUSH_URL_BUILDER failed", exc_info=True)
        url = ""
    if url:
        variables["push_url"] = str(url)
    return variables


def _has_seen(conv, msg, user_id: str) -> bool:
    """The recipient has the thread on screen (``presence.is_viewing``), or
    their read marker covers this very message. Per user, not per device: no
    request can name a device. Any failure is a no, so the push goes out."""
    from django.db.models import F

    from .models import ConversationParticipant
    from .presence import is_viewing

    try:
        # A stored marker past the thread's end covers nothing in particular.
        return ConversationParticipant.objects.filter(
            conversation=conv, user_id=user_id,
            last_read_seq__gte=msg.seq,
            last_read_seq__lte=F("conversation__last_seq"),
        ).exists() or is_viewing(user_id, conv.pk)
    except Exception:  # noqa: BLE001 — in doubt, deliver
        logger.warning(
            "stapel_chat: viewing check for %s failed; pushing", conv.pk, exc_info=True
        )
        return False


#: Digits and the punctuation people write a phone number with.
_PHONE = re.compile(r"\+?[\d\s().\-]{5,}")


def _sender_name(user) -> str:
    """The sender as a template may print them: full name, else username.

    A sign-in handle is often a contact, so anything shaped like an e-mail
    address or a phone number is passed over, and "" is the answer when
    nothing is left: this module owns no wording for an unnamed person.
    """
    for source in ("get_full_name", "get_username"):
        getter = getattr(user, source, None)
        name = str((getter() if callable(getter) else "") or "").strip()
        if name and "@" not in name and not _PHONE.fullmatch(name):
            return name
    return ""


def _message_variables(msg) -> dict:
    """What a mention, reply or direct-message template is given to say."""
    from .services import last_line_attachments

    types, count = last_line_attachments(attachments=msg.attachments, deleted=False)
    return {
        "message_id": str(msg.pk),
        "sender_id": str(msg.sender_id),
        "sender_name": _sender_name(msg.sender),
        "preview": (msg.body or "")[:PREVIEW_CHARS],
        "attachment_type": types[0] if types else "",
        "attachment_kind": _attachment_kind(types),
        "attachment_count": count,
    }


def _attachment_kind(types) -> str:
    """The one word for all of a message's attachments, as stapel-notifications'
    ``{message_label}`` reads it: ``photo`` for images alone, their common type,
    ``mixed`` for several types, ``""`` for none."""
    if len(types) > 1:
        return "mixed"
    return {"image": "photo"}.get(types[0], types[0]) if types else ""


def _user_ids(values) -> set:
    """``values`` that are well-formed user pks, as str; the rest dropped.

    Mention ids and a host's audience are caller-supplied: one malformed id
    must not fail the query that resolves the valid ones (nor, after commit,
    the request that sent the message).
    """
    from django.contrib.auth import get_user_model
    from django.core.exceptions import ValidationError

    pk = get_user_model()._meta.pk
    out = set()
    for value in values or ():
        if value in (None, ""):
            continue
        try:
            out.add(str(pk.to_python(value)))
        except (ValidationError, ValueError, TypeError):
            continue
    return out


def _readers(conv, user_ids) -> set:
    """The subset of ``user_ids`` that read ``conv`` right now."""
    from . import gate
    from .cutoff import governs
    from .models import ConversationParticipant
    from .services import is_room

    ids = _user_ids(user_ids)
    if not ids:
        return set()
    if is_room(conv):
        from .access import AccessChecker, resolve_access

        access = resolve_access([conv]).get(conv.pk)
        try:
            return AccessChecker().readers(conv, access, ids)
        except Exception:  # noqa: BLE001 — unresolvable is closed
            logger.warning("stapel_chat: readers of %s unresolvable", conv.pk)
            return set()
    rows = ConversationParticipant.objects.filter(
        conversation=conv, user_id__in=list(ids), left_at__isnull=True
    )
    if governs(conv):
        # The message being announced has just asked and stored who is outside.
        rows = rows.filter(cut_seq__isnull=True)
    try:
        # The question the inbox asks: a row outlives the scope that made it.
        return set(gate.inbox_readers(conv, rows.values_list("user_id", flat=True)))
    except Exception:  # noqa: BLE001 — unresolvable is closed
        logger.warning("stapel_chat: readers of %s unresolvable", conv.pk)
        return set()


def _within_boundary(conv, sender_id: str, user_ids: set) -> set:
    """``user_ids`` without those a ROOM's message may not notify: they share
    no active workspace with its sender, or nobody could say. The message is
    sent either way. Group and direct threads have decided it by now."""
    from . import boundary
    from .services import is_room

    if not is_room(conv) or not user_ids or not boundary.boundary_on():
        return user_ids
    try:
        return user_ids - boundary.outside(boundary.MENTION, sender_id, user_ids)
    except boundary.WorkspaceCheckUnavailable:
        logger.warning("stapel_chat: nobody notified in %s: no membership answer", conv.pk)
        return set()


def _send(kind: str, user_id: str, *, dedup: str, variables: dict) -> None:
    from stapel_core.notifications.publish import request_notification

    request_notification(
        notification_type(kind),
        user_id=str(user_id),
        variables=variables,
        source_service="stapel-chat",
        dedup_key=f"chat.{kind}.{dedup}.{user_id}"[:200],
    )


def named_ids(mention_ids) -> list:
    """The users a message names: well-formed, distinct, within the cap."""
    return sorted(_user_ids(list(mention_ids or ())[:MAX_MENTIONS]))


def replied_to(msg) -> dict | None:
    """``sender_id`` and ``deleted_at`` of the message ``msg`` replies to. Read
    apart from ``msg``, so nothing downstream sees a cached original."""
    if not msg.reply_to_id:
        return None
    return type(msg).objects.filter(pk=msg.reply_to_id).values(
        "sender_id", "deleted_at"
    ).first()


def push_candidates(msg, conv, mention_ids=(), parent=None) -> dict:
    """``{user id: kind}`` the push rules pick for a new message, one kind per
    person: mention wins over reply, reply over direct message. Before the
    send-time filters of :func:`message_recipients`, which only removes.
    ``parent`` is :func:`replied_to`, where the caller has read it."""
    from .models import ConversationKind

    sender = str(msg.sender_id) if msg.sender_id else ""
    if not sender or msg.kind != "text":
        return {}
    wanted: dict[str, str] = {}
    if direct_message_push_enabled() and conv.kind == ConversationKind.DIRECT:
        for uid in conv.participants.values_list("user_id", flat=True):
            wanted[str(uid)] = KIND_DIRECT_MESSAGE
    if notification_type(KIND_REPLY) and msg.reply_to_id:
        parent = parent or replied_to(msg)
        if parent and parent["sender_id"] and parent["deleted_at"] is None:
            wanted[str(parent["sender_id"])] = KIND_REPLY
    if notification_type(KIND_MENTION):
        for uid in named_ids(mention_ids):
            wanted[uid] = KIND_MENTION
    wanted.pop(sender, None)
    return wanted


def event_fields(msg, conv, mention_ids=()) -> dict:
    """What the ``chat.message`` Action says about who a message is for.
    ``mention_ids`` that cannot be read is ``None`` there, never a failed send."""
    try:
        named = named_ids(mention_ids)
    except Exception:  # noqa: BLE001
        named, mention_ids = None, ()
    parent = replied_to(msg)
    author = parent and parent["sender_id"]
    return {
        "mention_ids": named,
        "reply_to_sender_id": str(author) if author else None,
        "push_candidate_ids": sorted(push_candidates(msg, conv, mention_ids, parent)),
    }


def message_recipients(msg, conv, mention_ids=()) -> dict:
    """``{user id: kind}`` to push now: the candidates who read the
    conversation, share the sender's workspace where that is asked, and, for a
    direct message, have not already seen it."""
    wanted = push_candidates(msg, conv, mention_ids)
    if not wanted:
        return {}
    sender = str(msg.sender_id)
    readers = _within_boundary(conv, sender, _readers(conv, wanted))
    return {
        u: k for u, k in wanted.items()
        if u in readers
        and not (k == KIND_DIRECT_MESSAGE and _has_seen(conv, msg, u))
    }


def schedule_message_notifications(msg, conv, mention_ids=()) -> None:
    """After commit, notify the people a new message names or answers."""
    if not (
        notification_type(KIND_MENTION)
        or notification_type(KIND_REPLY)
        or direct_message_push_enabled()
    ):
        return

    def _go():
        # What the message is now, not what it was when it was scheduled.
        msg.refresh_from_db(fields=["hidden_at", "deleted_at", "body", "attachments"])
        if msg.hidden_at is not None or msg.deleted_at is not None:
            return
        for user_id, kind in message_recipients(msg, conv, mention_ids).items():
            _send(kind, user_id, dedup=str(msg.pk), variables={
                **_link_variables(kind, conv, msg),
                **_message_variables(msg),
                "title": conv.title,
            })

    transaction.on_commit(_guarded(_go, msg.pk))


def _guarded(callback, subject):
    """An on-commit notification runs after the write committed: whatever it
    raises must cost a log line, never the caller's response."""

    def run():
        try:
            callback()
        except Exception:  # noqa: BLE001 — a notification is never worth a 500
            logger.warning(
                "stapel_chat: notifications for %s failed", subject, exc_info=True
            )

    return run


def schedule_topic_notifications(conv, creator) -> None:
    """After commit, tell the scope's topic audience about a new topic."""
    if not notification_type(KIND_NEW_TOPIC):
        return
    from .scope import get_scope_provider

    def _go():
        try:
            audience = get_scope_provider().topic_audience(conv.scope_key, conv)
        except Exception:  # noqa: BLE001 — a notification is never worth a 500
            logger.warning("stapel_chat: topic audience for %s unavailable", conv.pk)
            return
        ids = _user_ids(audience) - {str(getattr(creator, "pk", ""))}
        for user_id in sorted(_readers(conv, ids)):
            _send(KIND_NEW_TOPIC, user_id, dedup=str(conv.pk), variables={
                **_link_variables(KIND_NEW_TOPIC, conv),
                "title": conv.title,
                "description": conv.description[:PREVIEW_CHARS],
                "creator_id": str(creator.pk) if creator is not None else None,
            })

    transaction.on_commit(_guarded(_go, conv.pk))


__all__ = [
    "KINDS",
    "KIND_DIRECT_MESSAGE",
    "KIND_MENTION",
    "KIND_NEW_TOPIC",
    "KIND_REPLY",
    "MAX_MENTIONS",
    "default_push_url",
    "direct_message_push_enabled",
    "event_fields",
    "message_recipients",
    "named_ids",
    "notification_type",
    "push_candidates",
    "replied_to",
    "schedule_message_notifications",
    "schedule_topic_notifications",
]
