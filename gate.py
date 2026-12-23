"""Who may use a conversation at all: one decision for REST and the socket.

Three questions, in this order, and neither transport skips one:

1. **The host's scope** (:func:`in_scope`): ``SCOPE_PROVIDER.filter``, asked
   with the request at hand. The socket's request is its handshake
   (:func:`handshake_request`), so a conversation the host's filter leaves out
   is closed there as it is 404 over REST.
2. **Membership** (:func:`reader`): the participant row of an explicit thread,
   the scope provider and the access policy of a room.
3. **The kind** (:func:`kind_enabled`, :func:`offered`): an explicit thread
   whose kind is not in ``CHAT_KINDS`` is read-only, or absent altogether
   where ``DISABLED_KINDS_READABLE`` is off.

Who may *write* is decided one layer down, in :mod:`stapel_chat.services`
(blocks, the authorizer, the workspace boundary, the kind), which both
transports call.
"""
from __future__ import annotations

import logging

from .models import Conversation, ConversationKind, ConversationParticipant, Membership

logger = logging.getLogger(__name__)


def kind_enabled(conv: Conversation) -> bool:
    """Whether ``conv`` may be written into as far as ``CHAT_KINDS`` goes.

    Explicit threads only. A room is opened and closed by its scope provider
    and its own ``closed`` state, and a deployment may offer rooms without
    offering ad-hoc groups.
    """
    from .conf import chat_settings

    return conv.membership != Membership.EXPLICIT or conv.kind in chat_settings.CHAT_KINDS


def disabled_kinds() -> list:
    from .conf import chat_settings

    return [k for k in ConversationKind.values if k not in chat_settings.CHAT_KINDS]


def offered(qs):
    """``qs`` without the threads this deployment does not show."""
    from .conf import chat_settings

    kinds = disabled_kinds()
    if not kinds or chat_settings.DISABLED_KINDS_READABLE:
        return qs
    return qs.exclude(membership=Membership.EXPLICIT, kind__in=kinds)


def scoped(request):
    """Every conversation of the request's scope that is shown here."""
    from .scope import get_scope_provider

    return offered(get_scope_provider().filter(Conversation.objects.all(), request))


def handshake_request(scope: dict | None, user):
    """The websocket handshake as the request a scope provider takes: its
    path, headers, cookies and query, and ``user`` as the socket
    authenticated them."""
    from django.core.handlers.asgi import ASGIRequest
    from io import BytesIO
    from rest_framework.request import Request

    scope = scope or {}
    raw = ASGIRequest(
        {
            "path": "/", "query_string": b"", "headers": [], **scope,
            "type": "http", "method": "GET",
        },
        BytesIO(),
    )
    if scope.get("session") is not None:
        raw.session = scope["session"]
    raw.user = user
    request = Request(raw)
    request.user = user
    return request


def in_scope(conv: Conversation, request) -> bool:
    """Whether the host's scope admits ``request`` to ``conv``.

    ``filter`` answers. A browser opens a socket, and a link to a file, without
    the header that names the active scope, so where ``filter`` leaves the
    conversation out and the request is not in the conversation's scope, the
    question becomes whether the user is a member of that scope
    (``is_scope_member``). A support customer is not one and does not have to
    be. Inside the conversation's own scope ``filter`` is final.

    Raises what the provider raises for "could not find out".
    """
    from rest_framework.exceptions import APIException

    from .scope import get_scope_provider

    if not offered(Conversation.objects.filter(pk=conv.pk)).exists():
        return False
    provider = get_scope_provider()
    try:
        if provider.filter(Conversation.objects.all(), request).filter(pk=conv.pk).exists():
            return True
        if provider.resolve(request) == conv.scope_key:
            return False
    except APIException as exc:
        if exc.status_code >= 500:
            raise
        # The provider refuses a request that names no scope.
    if _is_support_customer(conv, request.user):
        return True
    return bool(provider.is_scope_member(request.user, conv.scope_key))


def inbox_readers(conv: Conversation, user_ids, *, unasked: bool = False) -> list:
    """Those of ``user_ids`` an explicit thread may still tell something outside
    its own stream: an INBOX frame, a push.

    The scope is asked as for a socket without headers (:func:`in_scope`): a
    participant row outlives the membership that let somebody in. ``unasked``
    is a line nobody authored, so nobody was asked yet whether the two people of
    a direct thread still share a workspace; apart, neither is told. A group's
    boundary is settled before the row is written (:mod:`stapel_chat.cutoff`),
    and support has its own rule.

    Raises what a provider raises for "could not find out".
    """
    from django.contrib.auth import get_user_model

    from . import boundary
    from .scope import DefaultScopeProvider, get_scope_provider

    ids = [str(uid) for uid in user_ids]
    if not ids or conv.kind not in (ConversationKind.DIRECT, ConversationKind.GROUP):
        return ids
    if unasked and conv.kind == ConversationKind.DIRECT and boundary.rule_applies():
        pair = [
            str(uid) for uid in ConversationParticipant.objects.filter(
                conversation_id=conv.pk
            ).values_list("user_id", flat=True)
        ]
        if len(pair) == 2 and boundary.outside(boundary.DIRECT_WRITE, pair[0], pair[1:]):
            return []
    provider = type(get_scope_provider())
    if all(
        getattr(provider, name) is getattr(DefaultScopeProvider, name)
        for name in ("filter", "is_scope_member")
    ):
        return ids  # one global scope
    users = get_user_model().objects.in_bulk(ids)
    admitted = {
        str(pk) for pk, user in users.items() if in_scope(conv, handshake_request(None, user))
    }
    return [uid for uid in ids if uid in admitted]


def _is_support_customer(conv: Conversation, user) -> bool:
    from .models import ParticipantRole

    return conv.kind == ConversationKind.SUPPORT and (
        ConversationParticipant.objects.filter(conversation=conv, user=user)
        .exclude(role=ParticipantRole.OPERATOR)
        .exists()
    )


def reader(conv: Conversation, user, *, row=None):
    """``user``'s participant row where they may read ``conv``, else ``None``.

    ``row`` is the row a caller has already loaded. In a room the row is made
    on first contact, after the scope provider and the access policy said yes;
    their refusals and outages are raised (:func:`services.room_participant`).
    """
    from . import services

    if services.is_room(conv):
        return services.room_participant(conv, user)
    if row is not None:
        return row
    return ConversationParticipant.objects.filter(
        conversation_id=conv.pk, user_id=user.pk
    ).first()


__all__ = [
    "disabled_kinds",
    "handshake_request",
    "in_scope",
    "inbox_readers",
    "kind_enabled",
    "offered",
    "reader",
    "scoped",
]
