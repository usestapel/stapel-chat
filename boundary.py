"""The workspace boundary: which two people the deployment lets meet in a chat.

Where stapel-workspaces is deployed, two people reach each other when both hold
an ACTIVE membership in one workspace at the moment of the action. A pending
invitation and a suspended membership do not count. Without workspaces nothing
here is asked. In direct threads a host's own ``DIRECT_MESSAGE_AUTHORIZER``
decides instead; groups, mentions and presence follow the boundary whatever
that authorizer is.

``WORKSPACE_BOUNDARY`` says whether the rule is on: ``required``, ``off``, or
``auto`` (:func:`boundary_on`). Once it is on, a question nobody answered is
:class:`WorkspaceCheckUnavailable` (503, retryable), never a yes.

Every place where a second person appears is a DOOR, listed in :data:`DOORS`,
and :func:`shared` (or :func:`outside`) is the only way to ask. What a conversation does with the
answer (who may write, who stops receiving) is :mod:`stapel_chat.cutoff`.

Workspaces is reached by name, never imported: ``workspaces.user_workspaces``
and ``workspaces.check_memberships`` (stapel-workspaces 0.42.0+).
"""
from __future__ import annotations

import logging
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field

from .blocks import BlockCheckUnavailable

logger = logging.getLogger(__name__)

MODE_AUTO = "auto"
MODE_REQUIRED = "required"
MODE_OFF = "off"
MODES = (MODE_AUTO, MODE_REQUIRED, MODE_OFF)

USER_WORKSPACES = "workspaces.user_workspaces"
CHECK_MEMBERSHIPS = "workspaces.check_memberships"

#: People in one question, the anchor included: the provider's own limit.
MEMBERS_PER_CALL = 1000

DIRECT_OPEN = "direct.open"
DIRECT_WRITE = "direct.write"
GROUP_CREATE = "group.create"
GROUP_MEMBERS = "group.members"
MENTION = "mention"
PRESENCE = "presence"
SUPPORT_OPERATE = "support.operate"

#: Every door, and what passing it means. A door that is not here cannot ask.
DOORS = {
    DIRECT_OPEN: "a new direct thread",
    DIRECT_WRITE: "a message, an edit, typing or a receipt in a direct thread",
    GROUP_CREATE: "the people a new group is created with",
    GROUP_MEMBERS: "a group's participants, for every write and delivery in it",
    MENTION: "the notification of a mention or a reply in a room",
    PRESENCE: "whether somebody is online, in any conversation",
    SUPPORT_OPERATE: "the support queue, claiming a thread and operating it",
}


class WorkspaceCheckUnavailable(BlockCheckUnavailable):
    """Workspace membership could not be asked (503, retryable).

    A subclass, so a caller that already turns a block-store outage into a 503
    does the same with this one. ``known`` is what :func:`shared` had
    established by then.
    """

    known = None


def configured_mode() -> str:
    """``WORKSPACE_BOUNDARY`` normalized. An unknown value reads as
    ``required``: a typo must not open the boundary (``stapel_chat.E027``)."""
    from .conf import chat_settings

    raw = str(chat_settings.WORKSPACE_BOUNDARY or MODE_AUTO).strip().lower()
    return raw if raw in MODES else MODE_REQUIRED


def _transport() -> str:
    from stapel_core.comm import comm_setting

    return str(comm_setting("FUNCTION_TRANSPORT", "inprocess") or "")


def _installed() -> bool:
    from django.apps import apps

    return apps.is_installed("stapel_workspaces")


def workspaces_present() -> bool | None:
    """Whether this project has workspaces, or ``None`` when this process
    cannot tell (a bus transport names no providers, nor does a catch-all http
    route).

    Read from what is installed and how calls are routed. A
    ``STAPEL_WORKSPACES`` settings dict says nothing: a service may carry one
    without the package.
    """
    from stapel_core.comm import comm_setting, function_unreachable_reason

    if _installed():
        return True
    transport = _transport()
    if transport == "inprocess":
        return function_unreachable_reason(USER_WORKSPACES) is None
    if transport == "http":
        # Any route into workspaces counts, also one too narrow for the two
        # questions asked here: stapel_chat.E028 then says so.
        routes = list(comm_setting("FUNCTION_ROUTES", {}) or {})
        if any(
            prefix and (prefix.startswith("workspaces.") or USER_WORKSPACES.startswith(prefix))
            for prefix in routes
        ):
            return True
        # A catch-all route leads everywhere and says nothing.
        return None if "" in routes else False
    return None


def boundary_on() -> bool:
    """The resolved ``WORKSPACE_BOUNDARY``. ``auto`` is on exactly where
    workspaces are known to be here."""
    mode = configured_mode()
    if mode == MODE_AUTO:
        return workspaces_present() is True
    return mode == MODE_REQUIRED


def rule_applies() -> bool:
    """Whether the shared-workspace rule decides about DIRECT THREADS: the
    boundary is on and the host names no authorizer of its own. Everything else
    asks :func:`boundary_on`."""
    from .authorize import shared_workspace
    from .conf import chat_settings

    try:
        if chat_settings.DIRECT_MESSAGE_AUTHORIZER is not shared_workspace:
            return False
    except Exception:  # noqa: BLE001 — unusable (E023): closed, not open
        logger.warning("stapel_chat: DIRECT_MESSAGE_AUTHORIZER unusable", exc_info=True)
    return boundary_on()


def unaskable_reason() -> str:
    """Why membership cannot be asked from this process, or ``""``."""
    from stapel_core.comm import function_registry, function_unreachable_reason

    for name in (USER_WORKSPACES, CHECK_MEMBERSHIPS):
        if _installed():
            if name not in function_registry.names():
                return f"the installed stapel-workspaces does not provide {name}"
        else:
            reason = function_unreachable_reason(name)
            if reason:
                return reason
    return ""


# ── asking ───────────────────────────────────────────────────────────────


def _now() -> float:
    return time.monotonic()


class _Budget:
    """One time limit for a whole question, however many calls it takes."""

    def __init__(self):
        from .conf import DEFAULTS, chat_settings

        try:
            limit = float(chat_settings.WORKSPACE_TIMEOUT_S)
        except (TypeError, ValueError):
            limit = DEFAULTS["WORKSPACE_TIMEOUT_S"]
        self.deadline = _now() + limit

    def left(self) -> float:
        left = self.deadline - _now()
        if left <= 0:
            raise WorkspaceCheckUnavailable("workspace check ran out of time")
        return left


def _ask(name: str, payload: dict, budget: _Budget, key: str) -> list:
    """The list under ``key`` in ``name``'s answer. Any failure or any other
    shape is no answer."""
    from stapel_core.comm import call, function_registry

    timeout = budget.left()
    try:
        if _installed() and _transport() != "inprocess":
            # The provider is in this process: no reason to go over the wire.
            answer = function_registry.get(name)(payload)
        else:
            # No reply key: membership is asked anew by every attempt.
            answer = call(name, payload, timeout=timeout, reply_key="")
        rows = answer[key]
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise TypeError(f"{key} is not a list of objects")
        return rows
    except Exception as exc:  # noqa: BLE001 — an outage is not a yes
        logger.warning("stapel_chat: workspace check via %r failed: %s", name, exc)
        raise WorkspaceCheckUnavailable(str(exc)) from exc


def _workspaces_of(user_id: str, budget: _Budget) -> list:
    """The ids of the workspaces ``user_id`` is an active member of."""
    rows = _ask(USER_WORKSPACES, {"user_id": user_id}, budget, "workspaces")
    if not all(row.get("id") for row in rows):
        raise WorkspaceCheckUnavailable(f"{USER_WORKSPACES} named no id")
    return [str(row["id"]) for row in rows]


def _members_of(workspace_id: str, user_ids, budget: _Budget) -> set:
    """The active members of one workspace among ``user_ids``."""
    ids = [str(uid) for uid in user_ids]
    rows = _ask(
        CHECK_MEMBERSHIPS, {"workspace_id": workspace_id, "user_ids": ids}, budget, "results"
    )
    verdicts = {str(row.get("user_id")): row.get("is_member") for row in rows}
    if not all(isinstance(verdicts.get(uid), bool) for uid in ids):
        raise WorkspaceCheckUnavailable(f"{CHECK_MEMBERSHIPS} left somebody out")
    return {uid for uid in ids if verdicts[uid]}


@dataclass(frozen=True)
class Shared:
    """Who shares an active workspace with the anchor: ``inside`` maps a person
    (str id) to a workspace they share, ``outside`` are those who share none.
    ``moved``, in an unfinished answer, are those not where their hint says and
    not found elsewhere yet. ``anchor_active`` is False when the anchor is an
    active member of no workspace at all."""

    inside: dict = field(default_factory=dict)
    outside: frozenset = frozenset()
    moved: frozenset = frozenset()
    anchor_active: bool = True


def shared(door: str, anchor_id, user_ids, hints=None) -> Shared:
    """Which of ``user_ids`` share an active workspace with ``anchor_id`` now.
    An id that names nobody is outside.

    ``hints`` maps a person to the workspace they were last found in. It only
    decides what is asked first: whoever is inside was confirmed by this call,
    together with the anchor.

    The number of calls does not grow with the anchor's workspaces: one per
    distinct hint, and for whoever that leaves, the anchor's list and at most
    two per person (their own list, one confirmation). A confirmation is asked
    about everybody left, so one settles all who are in that workspace. A common
    workspace that lists somebody without admitting them adds one.

    Raises :class:`WorkspaceCheckUnavailable`, carrying what was established
    before the answers stopped.
    """
    if door not in DOORS:
        raise LookupError(f"unknown door {door!r}")
    anchor = str(anchor_id)
    left = {str(uid) for uid in user_ids} - {anchor}
    inside: dict = {}
    out: set = set()
    if not left:
        return Shared()
    places = {str(uid): str(ws) for uid, ws in (hints or {}).items() if ws and str(uid) in left}
    budget, asked, moved, listed, refused = _Budget(), set(), set(), [], set()

    def confirm(workspace_id: str) -> None:
        asked.add(workspace_id)
        waiting, step = sorted(left), MEMBERS_PER_CALL - 1
        for start in range(0, len(waiting), step):
            members = _members_of(
                workspace_id, [anchor, *waiting[start:start + step]], budget
            )
            if anchor not in members:
                refused.add(workspace_id)
                return
            inside.update(dict.fromkeys(members - {anchor}, workspace_id))
            left.difference_update(members)
            moved.update(uid for uid in left if places.get(uid) == workspace_id)

    def settle(people) -> None:
        """Look for ``people`` in the anchor's workspaces not asked yet."""
        if not left & people:
            return
        if not listed:
            listed.append(_workspaces_of(anchor, budget))
        rest = [ws for ws in listed[0] if ws not in asked]
        # By workspace where that is cheaper. A caller that keeps hints goes
        # person by person sooner: each answer then settles somebody for good,
        # and a question that ran out of time has less left the next time.
        many = 2 * len(left) if hints is None else len(left) // 4
        if len(rest) <= max(2, many):
            for workspace_id in rest:
                if left:
                    confirm(workspace_id)
            out.update(left)
            left.clear()
            return
        for uid in sorted(people):
            if uid not in left:
                continue
            theirs = set(_workspaces_of(uid, budget))
            # A list may name a workspace that does not admit them (it requires
            # a second factor), so membership is still what decides.
            for workspace_id in rest:
                if uid in left and workspace_id in theirs and workspace_id not in asked:
                    confirm(workspace_id)
            if uid in left:
                left.discard(uid)
                out.add(uid)

    def anchored() -> bool:
        return bool(inside) or (bool(listed) and not set(listed[0]) <= refused)

    try:
        # Whoever has no hint goes first: hints are asked again by every
        # attempt, so what they leave no time for would never be answered.
        settle(left - set(places))
        for workspace_id, _count in Counter(places.values()).most_common():
            if workspace_id not in asked and any(
                places.get(uid) == workspace_id for uid in left
            ):
                confirm(workspace_id)
        settle(set(left))
        return Shared(inside, frozenset(out), anchor_active=anchored())
    except WorkspaceCheckUnavailable as exc:
        exc.known = Shared(
            inside, frozenset(out), frozenset(moved - set(inside) - out), anchored()
        )
        raise


def outside(door: str, anchor_id, user_ids) -> frozenset:
    """Those of ``user_ids`` (as str) who share no active workspace with
    ``anchor_id`` now: :func:`shared` without the rest of its answer."""
    return shared(door, anchor_id, user_ids).outside


def active(door: str, user_ids) -> frozenset:
    """Those of ``user_ids`` (as str) who are an active member of any workspace
    now. One call per person."""
    if door not in DOORS:
        raise LookupError(f"unknown door {door!r}")
    budget = _Budget()
    return frozenset(
        uid for uid in sorted({str(u) for u in user_ids}) if _workspaces_of(uid, budget)
    )


def found_in(door: str, workspace_ids, user_ids) -> dict:
    """Which of ``user_ids`` (as str) are active members, now, of one of
    ``workspace_ids``, and of which. At most one call per workspace."""
    if door not in DOORS:
        raise LookupError(f"unknown door {door!r}")
    budget, found, left = _Budget(), {}, {str(uid) for uid in user_ids}
    for workspace_id in sorted({str(ws) for ws in workspace_ids}):
        people = sorted(left)
        for start in range(0, len(people), MEMBERS_PER_CALL):
            members = _members_of(
                workspace_id, people[start:start + MEMBERS_PER_CALL], budget
            )
            found.update(dict.fromkeys(members, workspace_id))
            left -= members
    return found


def still_in(door: str, places: dict) -> frozenset:
    """Those people (str ids) who are active members, now, of the workspace
    ``places`` names for them. One call per workspace."""
    if door not in DOORS:
        raise LookupError(f"unknown door {door!r}")
    budget, found, groups = _Budget(), set(), {}
    for uid, workspace_id in places.items():
        groups.setdefault(str(workspace_id), []).append(str(uid))
    for workspace_id, people in sorted(groups.items()):
        for start in range(0, len(people), MEMBERS_PER_CALL):
            found |= _members_of(
                workspace_id, people[start:start + MEMBERS_PER_CALL], budget
            )
    return frozenset(found)


# ── support ──────────────────────────────────────────────────────────────


def support_workspace_id() -> str:
    from .conf import chat_settings

    return str(chat_settings.SUPPORT_WORKSPACE_ID or "").strip()


def valid_workspace_id(value: str) -> bool:
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def support_ruled() -> bool:
    """Whether ``SUPPORT_WORKSPACE_ID`` decides who operates support: the
    shipped ``can_operate`` is in use, and the setting is given or the boundary
    is on. A host's own ``can_operate`` is never overruled."""
    from .conf import chat_settings
    from .scope import DefaultScopeProvider

    provider = chat_settings.SCOPE_PROVIDER
    cls = provider if isinstance(provider, type) else type(provider)
    if getattr(cls, "can_operate", None) is not DefaultScopeProvider.can_operate:
        return False
    return bool(support_workspace_id()) or boundary_on()


def not_support(user_ids) -> frozenset:
    """Those of ``user_ids`` (as str) who may not operate support: not active
    members of ``SUPPORT_WORKSPACE_ID``, or everybody while it is unset. Ask
    only where :func:`support_ruled`."""
    ids = sorted({str(uid) for uid in user_ids})
    workspace_id = support_workspace_id()
    if not ids or not workspace_id:
        return frozenset(ids)
    if not valid_workspace_id(workspace_id):
        raise WorkspaceCheckUnavailable("SUPPORT_WORKSPACE_ID is not a workspace id")
    budget, members = _Budget(), set()
    for start in range(0, len(ids), MEMBERS_PER_CALL):
        members |= _members_of(workspace_id, ids[start:start + MEMBERS_PER_CALL], budget)
    return frozenset(ids) - members


__all__ = [
    "DIRECT_OPEN",
    "DIRECT_WRITE",
    "DOORS",
    "GROUP_CREATE",
    "GROUP_MEMBERS",
    "MENTION",
    "MODES",
    "MODE_AUTO",
    "MODE_OFF",
    "MODE_REQUIRED",
    "PRESENCE",
    "SUPPORT_OPERATE",
    "Shared",
    "WorkspaceCheckUnavailable",
    "boundary_on",
    "active",
    "configured_mode",
    "not_support",
    "outside",
    "rule_applies",
    "shared",
    "found_in",
    "still_in",
    "support_ruled",
    "unaskable_reason",
    "workspaces_present",
]
