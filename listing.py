"""Which conversations are shown.

A direct conversation that holds no message and no call is on nobody's list and
reaches nobody's inbox stream. It exists, and whatever is asked of it by id is
answered. Groups, rooms and support threads are always shown.

A message is any row the thread has, a tombstone included, except a
line this library writes by itself about the conversation
(:data:`LIBRARY_LINE_MARKERS`). A line a host or a sibling service posts, a
call's among them, is a message.
"""
from django.db.models import OuterRef, Q, Subquery

from .models import Conversation, ConversationKind, Message, MessageKind

#: A participant left; the body carries their id after a colon.
SYSTEM_MARKER_LEFT = "chat.participant.left"
SYSTEM_MARKER_ROOM_CLOSED = "chat.room.closed"
SYSTEM_MARKER_ROOM_REOPENED = "chat.room.reopened"
SYSTEM_MARKER_SUPPORT_ASSIGNED = "chat.support.assigned"
SYSTEM_MARKER_SUPPORT_RESOLVED = "chat.support.resolved"
SYSTEM_MARKER_SUPPORT_REOPENED = "chat.support.reopened"

#: Every line this library writes by itself. One of these alone does not make a
#: direct conversation shown, so a new one belongs here.
LIBRARY_LINE_MARKERS = (
    SYSTEM_MARKER_LEFT,
    SYSTEM_MARKER_ROOM_CLOSED,
    SYSTEM_MARKER_ROOM_REOPENED,
    SYSTEM_MARKER_SUPPORT_ASSIGNED,
    SYSTEM_MARKER_SUPPORT_RESOLVED,
    SYSTEM_MARKER_SUPPORT_REOPENED,
)


def is_library_line(msg) -> bool:
    return msg.kind == MessageKind.SYSTEM and msg.body.partition(":")[0] in LIBRARY_LINE_MARKERS


def _library_lines() -> Q:
    """:func:`is_library_line` in SQL."""
    bodies = Q(body__in=LIBRARY_LINE_MARKERS)
    for marker in LIBRARY_LINE_MARKERS:
        bodies |= Q(body__startswith=f"{marker}:")
    return Q(kind=MessageKind.SYSTEM) & bodies


def listed(qs):
    """``qs``, a conversation queryset, without the ones that are not shown.

    One correlated subquery over the ``(conversation, seq)`` index, which stops
    at the thread's first message. A scalar subquery and not ``EXISTS``:
    PostgreSQL may answer an ``EXISTS`` under an ``OR`` by hashing it, which
    reads the whole message table, other people's threads included.
    """
    content = (
        Message.objects.filter(conversation=OuterRef("pk"))
        .exclude(_library_lines())
        .order_by("seq")
    )
    return qs.alias(first_message_seq=Subquery(content.values("seq")[:1])).filter(
        ~Q(kind=ConversationKind.DIRECT) | Q(first_message_seq__isnull=False)
    )


def is_listed(conversation_id) -> bool:
    return listed(Conversation.objects.filter(pk=conversation_id)).exists()
