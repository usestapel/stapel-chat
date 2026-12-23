"""The workspace boundary: which two people the deployment lets meet in a chat.

Where stapel-workspaces is deployed and the host names no
``DIRECT_MESSAGE_AUTHORIZER`` of its own, two people reach each other when both
hold an ACTIVE membership in one workspace at the moment of the action. A
pending invitation and a suspended membership do not count. Without workspaces
nothing here is asked.

``WORKSPACE_BOUNDARY`` says whether the rule is on: ``required``, ``off``, or
``auto`` (:func:`boundary_on`). Once it is on, a question nobody answered is
:class:`WorkspaceCheckUnavailable` (503, retryable), never a yes.

Every place where a second person appears is a DOOR, listed in :data:`DOORS`,
and :func:`outside` is the only way to ask. What a conversation does with the
answer (who may write, who stops receiving) is :mod:`stapel_chat.cutoff`.

Workspaces is reached by name, never imported: ``workspaces.user_workspaces``
and ``workspaces.check_memberships`` (stapel-workspaces 0.42.0+).
"""
from __future__ import annotations

import logging
import time
import uuid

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
    PRESENCE: "whether somebody is online",
    SUPPORT_OPERATE: "the support queue, claiming a thread and operating it",
}


class WorkspaceCheckUnavailable(BlockCheckUnavailable):
    """Workspace membership could not be asked (503, retryable).

    A subclass, so a caller that already turns a block-store outage into a 503
    does the same with this one.
    """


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
    cannot tell (a bus transport names no providers).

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
        return any(
            prefix and (prefix.startswith("workspaces.") or USER_WORKSPACES.startswith(prefix))
            for prefix in comm_setting("FUNCTION_ROUTES", {}) or {}
        )
    return None


def boundary_on() -> bool:
    """The resolved ``WORKSPACE_BOUNDARY``. ``auto`` is on exactly where
    workspaces are known to be here."""
    mode = configured_mode()
    if mode == MODE_AUTO:
        return workspaces_present() is True
    return mode == MODE_REQUIRED


def rule_applies() -> bool:
    """Whether the shared-workspace rule decides who meets whom: the boundary
    is on and the host names no authorizer of its own."""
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


def outside(door: str, anchor_id, user_ids) -> frozenset:
    """Those of ``user_ids`` (as str) who share no active workspace with
    ``anchor_id`` now. An id that names nobody is outside too.

    One call for the anchor's workspaces, then one per workspace until
    everybody is found. Raises :class:`WorkspaceCheckUnavailable`.
    """
    if door not in DOORS:
        raise LookupError(f"unknown door {door!r}")
    anchor = str(anchor_id)
    left = {str(uid) for uid in user_ids} - {anchor}
    if not left:
        return frozenset()
    budget = _Budget()
    for row in _ask(USER_WORKSPACES, {"user_id": anchor}, budget, "workspaces"):
        if not row.get("id"):
            raise WorkspaceCheckUnavailable(f"{USER_WORKSPACES} named no id")
        waiting, step = sorted(left), MEMBERS_PER_CALL - 1
        for start in range(0, len(waiting), step):
            members = _members_of(
                str(row["id"]), [anchor, *waiting[start:start + step]], budget
            )
            if anchor not in members:
                break
            left -= members
        if not left:
            break
    return frozenset(left)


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
    "WorkspaceCheckUnavailable",
    "boundary_on",
    "configured_mode",
    "not_support",
    "outside",
    "rule_applies",
    "support_ruled",
    "unaskable_reason",
    "workspaces_present",
]
