"""Who may reach whom — the ``DIRECT_MESSAGE_AUTHORIZER`` seam.

A dotted path to a plain function ``(initiator, target_id, context) -> bool``,
asked before a direct thread is opened, before anything is written into one (a
message or an edit), and for each person somebody puts into a group.

The default, :func:`shared_workspace`, lets two people meet who share an active
workspace, and in a project without workspaces any signed-in user write to any
other (:mod:`stapel_chat.boundary`). :func:`allow_any` is the open rule, named by
a host that wants it: a marketplace, one directory over many workspaces.

Whatever is named here decides direct threads. A group's participants, the
notification of a mention and presence follow the workspace boundary as well;
only ``WORKSPACE_BOUNDARY=off`` opens those.

**Fail-closed.** Only ``True`` itself allows. An authorizer that raises, cannot
be imported, or answers with anything else (nothing, a string, a coroutine)
refuses. The refusal is ``services.SendRefused``, the same one a
block gives, and a target that does not exist gives it too: a caller cannot
tell the three apart.

The initiator is whoever acts now, so in an existing thread the pair is asked
in both directions. A policy about FIRST contact ("only a buyer may open")
answers ``True`` for :data:`ACTION_SEND`.
"""
from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: A new direct thread is about to be created.
ACTION_OPEN = "open"
#: A message or an edit is about to be written into an existing one.
ACTION_SEND = "send"
#: The target is about to be put into a new group, with everybody else named.
ACTION_ADD = "add"


@dataclass(frozen=True)
class DirectContext:
    """What the authorizer is told beside the two people.

    ``conversation_id`` is ``None`` for everything but :data:`ACTION_SEND`.
    """

    action: str
    scope_key: str = ""
    conversation_id: str | None = None
    subject_type: str = ""
    subject_key: str = ""


def allow_any(initiator, target_id: str, context: DirectContext) -> bool:
    """Everybody may write to everybody in a direct thread, across workspaces
    too."""
    return True


def shared_workspace(initiator, target_id: str, context: DirectContext) -> bool:
    """The two share an active workspace; anybody may where the workspace
    boundary is off (the default).

    Raises :class:`~stapel_chat.boundary.WorkspaceCheckUnavailable` when
    membership cannot be asked. A host's own authorizer may call it.
    """
    from .boundary import DIRECT_OPEN, DIRECT_WRITE, GROUP_CREATE, boundary_on, outside

    if not boundary_on():
        return True
    door = {ACTION_SEND: DIRECT_WRITE, ACTION_ADD: GROUP_CREATE}.get(
        context.action, DIRECT_OPEN
    )
    return not outside(door, initiator.pk, [target_id])


def may_reach(initiator, target_id, context: DirectContext) -> bool:
    """The configured authorizer's answer; ``False`` for every uncertainty but
    one: workspace membership nobody could look up is a 503, not a refusal.

    ``target_id`` may name nobody: existence is the caller's check, made
    whatever the answer here is.
    """
    from .boundary import WorkspaceCheckUnavailable
    from .conf import chat_settings

    try:
        answer = chat_settings.DIRECT_MESSAGE_AUTHORIZER(
            initiator, str(target_id), context
        )
        if inspect.iscoroutine(answer):
            answer.close()
        if not isinstance(answer, bool):
            raise TypeError(f"expected a bool, got {type(answer).__name__}")
        return answer
    except WorkspaceCheckUnavailable:
        raise
    except Exception:  # noqa: BLE001 — no verdict is not a yes
        logger.warning(
            "stapel_chat: DIRECT_MESSAGE_AUTHORIZER gave no verdict; refusing",
            exc_info=True,
        )
        return False


def valid_cap(value) -> bool:
    """Whether ``value`` is a usable ``MAX_GROUP_PARTICIPANTS``."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def max_group_participants() -> int:
    """People one request may put into a group; the default for a setting that
    is no such number (``stapel_chat.E025`` at boot)."""
    from .conf import DEFAULTS, chat_settings

    value = chat_settings.MAX_GROUP_PARTICIPANTS
    return value if valid_cap(value) else DEFAULTS["MAX_GROUP_PARTICIPANTS"]


def problem_with(authorizer) -> str:
    """Why ``authorizer`` can never answer ``True`` or ``False``; "" when
    nothing visible stops it."""
    if not callable(authorizer):
        return "it is not a callable"
    if inspect.isclass(authorizer):
        return "it is a class, and calling it answers with an instance"
    if inspect.iscoroutinefunction(authorizer) or inspect.iscoroutinefunction(
        getattr(type(authorizer), "__call__", None)
    ):
        return "it is a coroutine function, and nothing awaits it"
    return ""


__all__ = [
    "ACTION_ADD",
    "ACTION_OPEN",
    "ACTION_SEND",
    "DirectContext",
    "allow_any",
    "max_group_participants",
    "may_reach",
    "problem_with",
    "shared_workspace",
    "valid_cap",
]
