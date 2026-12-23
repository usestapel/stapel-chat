"""Who may reach whom in a direct thread — the ``DIRECT_MESSAGE_AUTHORIZER`` seam.

A dotted path to ``(initiator, target_id, context) -> bool``, asked before a
direct thread is opened and before anything is written into one (a message or
an edit). The default, :func:`allow_any`, lets any signed-in user write to any
other: a marketplace or an internal directory may want that, a deployment
where a user id is public usually does not.

**Fail-closed.** An authorizer that raises, returns nothing or cannot be
imported refuses. The refusal is ``services.SendRefused``, the same one a
block gives, and a target that does not exist gives it too: a caller cannot
tell the three apart.

The initiator is whoever acts now, so in an existing thread the pair is asked
in both directions. A policy about FIRST contact ("only a buyer may open")
answers ``True`` for :data:`ACTION_SEND`.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: A new direct thread is about to be created.
ACTION_OPEN = "open"
#: A message or an edit is about to be written into an existing one.
ACTION_SEND = "send"


@dataclass(frozen=True)
class DirectContext:
    """What the authorizer is told beside the two people.

    ``conversation_id`` is ``None`` for :data:`ACTION_OPEN`.
    """

    action: str
    scope_key: str = ""
    conversation_id: str | None = None
    subject_type: str = ""
    subject_key: str = ""


def allow_any(initiator, target_id: str, context: DirectContext) -> bool:
    """Everybody may write to everybody (the default)."""
    return True


def may_reach(initiator, target_id, context: DirectContext) -> bool:
    """The configured authorizer's answer; ``False`` for every uncertainty.

    ``target_id`` may name nobody: existence is the caller's check, made
    whatever the answer here is.
    """
    from .conf import chat_settings

    try:
        return bool(
            chat_settings.DIRECT_MESSAGE_AUTHORIZER(initiator, str(target_id), context)
        )
    except Exception:  # noqa: BLE001 — no verdict is not a yes
        logger.warning(
            "stapel_chat: DIRECT_MESSAGE_AUTHORIZER gave no verdict; refusing",
            exc_info=True,
        )
        return False


__all__ = ["ACTION_OPEN", "ACTION_SEND", "DirectContext", "allow_any", "may_reach"]
