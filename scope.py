"""scope_key provider — the scope/operator extension seam.

The library is scope-agnostic: ``Conversation.scope_key`` is an opaque string
the host owns. A ``ScopeProvider`` (dotted path in
``STAPEL_CHAT["SCOPE_PROVIDER"]``) resolves the scope_key from the current
request, filters querysets by it, and answers the one authority question the
support surface needs: *may this caller act as an operator here?*

That last question used to have no seam, and its absence was a live
escalation. ``SupportAssignView`` was first-come-served behind
``IsAuthenticated``; assigning writes a ``ConversationParticipant`` with
``role=OPERATOR``; and every later check on the thread asks the participant
table — which now answers with the row the caller minted a moment ago. One
POST, and a stranger's support conversation was readable, postable and
resolvable. The participant row is not the bug: asking about it *first* was.

:meth:`ScopeProvider.can_operate` is the question that comes before it, and
the shipped provider answers it with the mandate rather than with
``is_authenticated``: an operator is staff of some workspace. Deliberately
NOT applied to the customer half — a person opening a support ticket
typically holds no mandate at all, and refusing them would close the product
to fix the door.
"""
from __future__ import annotations

from stapel_core.django.scope import MandateScopeMixin


class ScopeProvider:
    """Contract for scope resolution/filtering + operator authority. Subclass
    and point ``STAPEL_CHAT["SCOPE_PROVIDER"]`` at it to scope the chat."""

    def resolve(self, request) -> str:
        """Return the scope_key to stamp on conversations created via ``request``."""
        raise NotImplementedError

    def filter(self, queryset, request):
        """Restrict ``queryset`` to the scope visible to ``request``."""
        raise NotImplementedError

    def can_operate(self, request, conversation=None) -> bool:
        """May ``request``'s user act as a support OPERATOR — read the queue,
        claim a thread, resolve/reopen it — optionally in the context of
        ``conversation`` (whose ``scope_key`` a workspace-aware provider will
        want to check a capability against).

        Answer False for "no". Raise
        ``stapel_core.django.api.permissions.MandateUnavailable`` (503) for
        "could not find out": admitting on a failed lookup is how this seam
        was open in the first place.
        """
        raise NotImplementedError

    def is_scope_member(self, user, scope_key: str) -> bool:
        """May ``user`` read and post in a ROOM of ``scope_key``
        (``membership=scope``)? Asked on every room access — the participant
        row a room creates lazily holds markers, never the right to enter.

        Takes a user, not a request: the conversation socket asks it too.
        The base answer is ``False`` (closed) so a provider written before
        rooms existed admits nobody to one. Raise ``MandateUnavailable`` (503)
        for "could not find out".
        """
        return False

    def can_manage_rooms(self, request, scope_key: str) -> bool:
        """May ``request``'s user create a ROOM in ``scope_key`` (a titled
        thread the whole scope reads)? Base answer ``False`` (closed); raise
        ``MandateUnavailable`` for "could not find out"."""
        return False

    def can_update_rooms(self, request, scope_key: str) -> bool:
        """May ``request``'s user rename, describe, close/reopen, hide or pin
        a ROOM of ``scope_key`` (``PATCH /conversations/{id}``)?

        Defaults to :meth:`can_manage_rooms` — the 0.13 authority — so a
        provider written before topics answers exactly as it did. Override
        when creating a topic and managing one are different capabilities.
        """
        return self.can_manage_rooms(request, scope_key)

    def can_moderate(self, user, scope_key: str) -> bool:
        """May ``user`` hide, unhide and move messages in ``scope_key``, and
        read hidden messages there? Takes a user (asked per read too). Base
        answer ``False`` (closed)."""
        return False

    def topic_audience(self, scope_key: str, conversation) -> list:
        """User ids to notify when a manager opens a topic in ``scope_key``
        (``NOTIFICATION_TYPES["new_topic"]``). Chat cannot enumerate a
        scope; the host can. Each id is still filtered through the room's
        readers. Base answer: nobody."""
        return []

    def holds_capability(self, user, scope_key: str, capability: str) -> bool:
        """Does ``user`` hold ``capability`` in ``scope_key``?

        Asked by a room's access policy (``read_capability`` /
        ``write_capability``, :mod:`stapel_chat.access`). Takes a user, not a
        request, because the socket asks it too. Base answer ``False``
        (closed): a provider written before access policies existed admits
        nobody through a capability. Raise ``MandateUnavailable`` (503) for
        "could not find out".
        """
        return False

    def scope_members(self, user_ids, scope_key: str) -> set:
        """The subset of ``user_ids`` (str) that are members of ``scope_key``.

        The batch form of :meth:`is_scope_member`, asked when a message fans
        out to a room's inboxes. This base loops; a provider with a membership
        table should override it with one query.
        """
        from django.contrib.auth import get_user_model

        users = get_user_model().objects.filter(pk__in=list(user_ids))
        return {str(u.pk) for u in users if self.is_scope_member(u, scope_key)}

    def capability_holders(self, user_ids, scope_key: str, capability: str) -> set:
        """The subset of ``user_ids`` (str) holding ``capability`` in
        ``scope_key`` — the batch form of :meth:`holds_capability`. This base
        loops; override it with one query where the roles live in a table."""
        from django.contrib.auth import get_user_model

        users = get_user_model().objects.filter(pk__in=list(user_ids))
        return {
            str(u.pk) for u in users if self.holds_capability(u, scope_key, capability)
        }


class DefaultScopeProvider(MandateScopeMixin, ScopeProvider):
    """Single global scope: every conversation gets ``scope_key=""`` and no
    query is filtered by scope. Suitable for single-tenant hosts and tests.

    ``can_operate`` is the exception to "no-op": it answers with the third
    principal state (``stapel_core.django.scope``), so a registered account
    holding no mandate anywhere is not an operator of anything. In a genuinely
    standalone deployment — where nothing can answer that question and so
    nobody holds a mandate — it stays permissive, and ``checks.py`` says so
    out loud rather than leaving it implied. With ``SUPPORT_WORKSPACE_ID`` set,
    or the workspace boundary on, only that workspace's active members operate
    (:func:`stapel_chat.boundary.support_ruled`).

    Swap for a workspace-aware provider in production: this one closes the
    guest state, it does not separate one tenant's conversations from
    another's (``stapel_chat.E005``).
    """

    def resolve(self, request) -> str:
        return ""

    def filter(self, queryset, request):
        return queryset

    def can_operate(self, request, conversation=None) -> bool:
        from stapel_core.django.api.permissions import MandateUnavailable

        from . import boundary

        if not boundary.support_ruled():
            return self.mandate_admits(request)
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return False
        try:
            return not boundary.not_support([user.pk])
        except boundary.WorkspaceCheckUnavailable as exc:
            raise MandateUnavailable() from exc

    def is_scope_member(self, user, scope_key: str) -> bool:
        # One global scope: every active account is in it.
        return bool(
            user is not None
            and getattr(user, "is_authenticated", False)
            and getattr(user, "is_active", True)
        )

    def can_manage_rooms(self, request, scope_key: str) -> bool:
        # Same authority as a support operator: staff of some workspace.
        return self.mandate_admits(request)

    def can_moderate(self, user, scope_key: str) -> bool:
        # The staff mandate, like every other authority on this provider.
        return self.holds_capability(user, scope_key, "chat.moderate")

    def holds_capability(self, user, scope_key: str, capability: str) -> bool:
        # One global scope and no role table: every capability is the staff
        # mandate, the same answer room management and support get.
        from types import SimpleNamespace

        if user is None or not getattr(user, "is_authenticated", False):
            return False
        return self.mandate_admits(SimpleNamespace(user=user))


def get_scope_provider() -> ScopeProvider:
    """Resolve the configured provider (already import_string'd by conf)."""
    from .conf import chat_settings

    provider = chat_settings.SCOPE_PROVIDER
    return provider() if isinstance(provider, type) else provider
