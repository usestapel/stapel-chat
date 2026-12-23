"""Who may read and write a ROOM about a subject — the access policy seam.

A room (``membership=scope``) is read by the whole scope. That is right for a
community room and wrong for the correspondence on a tracked request (its
author plus the staff who handle it) or for staff-only notes beside it. The
host knows which is which; chat does not know what a "request" is and must
not learn. So the subject type's policy in :mod:`stapel_chat.subjects` may
name an access rule, and chat enforces it on every path a room is reached by.

A policy, as the host returns it::

    {
        "mode": "scope" | "restricted" | "staff",
        "participants": ["<user id>", ...],   # restricted only
        "read_capability": "<capability>",     # restricted: optional; staff: required
        "write_capability": "<capability>",    # optional, any mode
    }

* ``scope`` — every scope member reads (the 0.13 room). The default.
* ``restricted`` — readers are the explicit ``participants`` the host
  resolved (for example the subject's author) plus holders of
  ``read_capability`` in the room's scope.
* ``staff`` — readers are holders of ``read_capability`` only.

In every mode the reader must also be a member of the room's scope (the
provider's ``is_scope_member``): a capability is held *in* a scope. When
``write_capability`` is set, only readers who hold it may post.

Two ways for a subject type to declare it:

* ``access`` — a static policy dict, the same for every room of the type
  (staff-only notes).
* ``access_function`` — a comm Function resolving it per room, batched:
  ``{"subject_type", "scope_key", "keys": [...]}`` ->
  ``{"policies": {key: policy}}``. Asked on every access, never cached
  across requests, so a host flipping a subject's visibility changes who
  reads its room at the next check — no migration, nothing stored here.

**Unresolved is closed.** A function that fails, times out or omits a key
leaves that room unreadable for that check: a single read answers 503
(:class:`AccessUnavailable`), a list leaves the row out, a fan-out leaves the
recipient out. Never the scope-wide default — that would publish the very
correspondence the policy exists to keep private.

**An unregistered subject type is closed too.** The policy went with the
registration, and nobody can tell a room everybody read from one kept for two
people. Such a room answers 404 to every reader, is on no list and refuses the
socket. What acts for no user still reaches it (system lines, the admin,
erasure). Registering the type again opens it as before.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Iterable, Optional

from rest_framework import exceptions

logger = logging.getLogger(__name__)

MODE_SCOPE = "scope"
MODE_RESTRICTED = "restricted"
MODE_STAFF = "staff"
MODES = (MODE_SCOPE, MODE_RESTRICTED, MODE_STAFF)
#: Not a mode a host can name: the room's subject type is not registered.
MODE_UNREGISTERED = "unregistered"


class InvalidAccessPolicy(ValueError):
    """A policy that cannot be enforced as written."""


class AccessUnavailable(exceptions.APIException):
    """503 — the room's access policy could not be resolved right now.

    Not 403 and not the scope-wide default: "could not find out" is a fact
    about the deployment, and admitting on it is how a private thread leaks.
    """

    status_code = 503
    default_detail = "Cannot verify access to this conversation right now."
    default_code = "error.503.chat_access_unavailable"


@dataclass(frozen=True)
class RoomAccess:
    """One room's resolved policy. ``participants`` holds user ids as str."""

    mode: str = MODE_SCOPE
    participants: frozenset = field(default_factory=frozenset)
    read_capability: str = ""
    write_capability: str = ""

    @property
    def restricted(self) -> bool:
        return self.mode != MODE_SCOPE


#: The 0.13 room: the whole scope reads and writes.
OPEN = RoomAccess()


#: A room whose subject type nobody registers: no reader at all.
UNREGISTERED = RoomAccess(mode=MODE_UNREGISTERED)


def parse_policy(raw) -> RoomAccess:
    """A host-supplied policy dict -> :class:`RoomAccess`, or raise."""
    if raw is None:
        return OPEN
    if isinstance(raw, RoomAccess):
        return raw
    if not isinstance(raw, dict):
        raise InvalidAccessPolicy(f"a policy is a dict, not {type(raw).__name__}")
    mode = str(raw.get("mode") or MODE_SCOPE)
    if mode not in MODES:
        raise InvalidAccessPolicy(f"mode must be one of {MODES}, not {mode!r}")
    participants = raw.get("participants") or []
    if not isinstance(participants, (list, tuple, set, frozenset)):
        raise InvalidAccessPolicy("participants must be a list of user ids")
    read_cap = str(raw.get("read_capability") or "").strip()
    write_cap = str(raw.get("write_capability") or "").strip()
    if mode == MODE_STAFF and not read_cap:
        raise InvalidAccessPolicy("a staff-only room needs a read_capability")
    return RoomAccess(
        mode=mode,
        participants=frozenset(str(p) for p in participants if str(p or "").strip())
        if mode == MODE_RESTRICTED else frozenset(),
        read_capability=read_cap,
        write_capability=write_cap,
    )


def declares_access(policy: dict) -> bool:
    """Does a subject-type policy restrict its rooms at all?"""
    return bool(policy.get("access") or (policy.get("access_function") or "").strip())


def restricted_subject_types() -> tuple[str, ...]:
    """Names of the subject types whose rooms carry an access policy."""
    from .subjects import get_subject_types

    return tuple(sorted(n for n, p in get_subject_types().items() if declares_access(p)))


def unregistered_rooms(qs):
    """The rooms of ``qs`` about a subject type that is not registered."""
    from .models import Membership
    from .subjects import get_subject_types

    return qs.filter(membership=Membership.SCOPE).exclude(
        subject_type__in=["", *get_subject_types()]
    )


def is_unregistered(conv, types: dict | None = None) -> bool:
    if conv.membership != "scope" or not conv.subject_type:
        return False
    if types is None:
        from .subjects import get_subject_types

        types = get_subject_types()
    return conv.subject_type not in types


def _is_policy_room(conv, types: dict) -> bool:
    if conv.membership != "scope" or not conv.subject_type:
        return False
    policy = types.get(conv.subject_type)
    return bool(policy and declares_access(policy))


def resolve_access(conversations: Iterable) -> dict:
    """``[Conversation, ...] -> {conversation pk: RoomAccess | None}``.

    ``None`` means "could not be resolved" and is closed for every caller. A
    conversation that is not a room, has no subject, or whose subject type
    declares no access gets :data:`OPEN`; a room of a type that is not
    registered gets :data:`UNREGISTERED`. One comm call per (subject type,
    scope), never one per room.
    """
    from stapel_core.comm import call

    from .conf import chat_settings
    from .subjects import get_subject_types

    types = get_subject_types()
    out: dict = {}
    wanted: dict[tuple, list] = {}
    for conv in conversations:
        if is_unregistered(conv, types):
            out[conv.pk] = UNREGISTERED
            continue
        if not _is_policy_room(conv, types):
            out[conv.pk] = OPEN
            continue
        policy = types[conv.subject_type]
        static = policy.get("access")
        if static and not (policy.get("access_function") or "").strip():
            try:
                out[conv.pk] = parse_policy(static)
            except InvalidAccessPolicy:
                logger.warning(
                    "stapel_chat: subject type %r declares an invalid access policy",
                    conv.subject_type,
                )
                out[conv.pk] = None
            continue
        wanted.setdefault((conv.subject_type, conv.scope_key), []).append(conv)

    timeout = float(chat_settings.SUBJECT_CARD_TIMEOUT_S)
    for (subject_type, scope_key), convs in wanted.items():
        name = types[subject_type]["access_function"].strip()
        keys = sorted({c.subject_key for c in convs})
        try:
            answer = call(
                name,
                {"subject_type": subject_type, "scope_key": scope_key, "keys": keys},
                timeout=timeout,
            )
            policies = (answer or {}).get("policies") or {}
            if not isinstance(policies, dict):
                policies = {}
        except Exception as exc:  # noqa: BLE001 — closed, never a 500
            logger.warning(
                "stapel_chat: access function %r failed for %s: %s",
                name, subject_type, exc,
            )
            policies = {}
        for conv in convs:
            raw = policies.get(conv.subject_key)
            if raw is None:
                out[conv.pk] = None
                continue
            try:
                out[conv.pk] = parse_policy(raw)
            except InvalidAccessPolicy as exc:
                logger.warning(
                    "stapel_chat: access function %r answered an invalid policy "
                    "for %s:%s: %s", name, subject_type, conv.subject_key, exc,
                )
                out[conv.pk] = None
    return out


def access_of(conv) -> RoomAccess:
    """One room's policy, or raise :class:`AccessUnavailable`."""
    resolved = resolve_access([conv]).get(conv.pk)
    if resolved is None:
        raise AccessUnavailable()
    return resolved


class AccessChecker:
    """Answers "may this user read / write this room", memoizing provider
    questions for the life of one request or one fan-out.

    The scope provider is asked through its batch methods
    (``scope_members`` / ``capability_holders``), which a provider may
    override with one query each; the base implementation loops.
    """

    def __init__(self, provider=None):
        from .scope import get_scope_provider

        self.provider = provider or get_scope_provider()
        self._members: dict[tuple, bool] = {}
        self._caps: dict[tuple, bool] = {}

    def is_member(self, user, scope_key: str) -> bool:
        key = (str(user.pk), scope_key)
        if key not in self._members:
            self._members[key] = bool(self.provider.is_scope_member(user, scope_key))
        return self._members[key]

    def holds(self, user, scope_key: str, capability: str) -> bool:
        if not capability:
            return False
        key = (str(user.pk), scope_key, capability)
        if key not in self._caps:
            self._caps[key] = bool(
                self.provider.holds_capability(user, scope_key, capability)
            )
        return self._caps[key]

    def can_read(self, user, conv, access: Optional[RoomAccess]) -> bool:
        if access is None or user is None or access.mode == MODE_UNREGISTERED:
            return False
        if not self.is_member(user, conv.scope_key):
            return False
        if access.mode == MODE_SCOPE:
            return True
        if access.mode == MODE_RESTRICTED and str(user.pk) in access.participants:
            return True
        return self.holds(user, conv.scope_key, access.read_capability)

    def can_write(self, user, conv, access: Optional[RoomAccess]) -> bool:
        if not self.can_read(user, conv, access):
            return False
        if access.write_capability:
            return self.holds(user, conv.scope_key, access.write_capability)
        return True

    def listable(self, user, conv, access: Optional[RoomAccess]) -> bool:
        """:meth:`can_read` for a LIST: a provider that cannot answer for
        this room leaves this room out (closed) instead of failing the whole
        list — the other rooms on it were answered."""
        try:
            return self.can_read(user, conv, access)
        except Exception:  # noqa: BLE001 — closed for this row, never a 5xx
            logger.warning(
                "stapel_chat: could not decide whether %s reads room %s; left out",
                getattr(user, "pk", None), conv.pk, exc_info=True,
            )
            return False

    def postable(self, user, conv, access: Optional[RoomAccess]) -> bool:
        """:meth:`can_write` for a list row's ``can_post``: unanswerable is
        False, never a failed list."""
        try:
            return self.can_write(user, conv, access)
        except Exception:  # noqa: BLE001 — closed for this row, never a 5xx
            return False

    def readers(self, conv, access: Optional[RoomAccess], user_ids) -> set:
        """The subset of ``user_ids`` (str) that may read ``conv`` — batched."""
        ids = {str(u) for u in user_ids}
        if access is None or not ids or access.mode == MODE_UNREGISTERED:
            return set()
        members = set(self.provider.scope_members(ids, conv.scope_key))
        if access.mode == MODE_SCOPE:
            return members
        allowed = set()
        if access.mode == MODE_RESTRICTED:
            allowed |= members & access.participants
        rest = members - allowed
        if rest and access.read_capability:
            allowed |= set(
                self.provider.capability_holders(
                    rest, conv.scope_key, access.read_capability
                )
            )
        return allowed


__all__ = [
    "AccessChecker",
    "AccessUnavailable",
    "InvalidAccessPolicy",
    "MODES",
    "MODE_RESTRICTED",
    "MODE_SCOPE",
    "MODE_STAFF",
    "MODE_UNREGISTERED",
    "OPEN",
    "RoomAccess",
    "UNREGISTERED",
    "access_of",
    "declares_access",
    "is_unregistered",
    "parse_policy",
    "resolve_access",
    "restricted_subject_types",
    "unregistered_rooms",
]
