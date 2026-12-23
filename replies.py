"""The quote a reply draws: ``reply_preview``, computed at read time.

A reply stores only ``reply_to`` (the original's id). What a client draws in
the quote — who wrote the original, a line of its text, which attachments it
carried, a thumbnail — is read from the ORIGINAL'S row whenever the reply is
read, never copied onto the reply. That is what makes a quote of a message
deleted, hidden or moved since say so: there is no stored copy to go stale,
and nothing to rewrite when the original changes.

ONE builder, :func:`reply_preview`, feeds REST (``MessageResponse``), the
socket's message payload and the ``chat.message`` / ``chat.message.edited``
Actions, so the three cannot disagree. A page costs no extra query per reply:
history, replay and the fan-out load the original with ``select_related``.

Who sees what:

- a ``live`` original: its drawn line (the inbox's rule,
  :func:`services.drawn_last_line`), its attachment types and count (the
  inbox's :func:`services.last_line_attachments`) and its first visual
  attachment as a thumbnail, from the stored descriptor (no CDN call, no
  signed URL);
- ``deleted``, ``hidden`` or ``moved``: the id, seq, kind, author and the
  state, and nothing the original had. A hidden original is drawn hidden for
  EVERY reader, its author and the scope's moderators included — the quote is
  a projection like the inbox's ``last_message``, and those two read a hidden
  message whole by its id, over REST, never through somebody else's reply.
"""
from __future__ import annotations

import dataclasses

from .dto import AttachmentResponse

#: ``preview_kind`` values that depict the asset itself, so a quote can draw
#: them as a thumbnail (an image or GIF's blur, a video's poster). A waveform
#: and a document icon are not thumbnails.
THUMBNAIL_PREVIEW_KINDS = frozenset({"blur", "poster"})


def reply_state(original) -> str:
    """``live`` / ``deleted`` / ``hidden`` / ``moved`` — what ``original`` is now."""
    from .models import ReplyState

    if original.deleted_at is not None:
        return ReplyState.MOVED if original.moved_to_id else ReplyState.DELETED
    if original.hidden_at is not None:
        return ReplyState.HIDDEN
    return ReplyState.LIVE


def _thumbnail(original) -> dict | None:
    """The first visual attachment of a live original, in the
    ``AttachmentResponse`` shape, reference form (no URL is resolved)."""
    from .attachments import get_attachment_types, stored_attachments

    registry = get_attachment_types()
    for item in stored_attachments(original):
        kind = item.get("preview_kind")
        if kind is None:
            kind = (registry.get(item.get("type") or "") or {}).get("preview_kind")
        if kind in THUMBNAIL_PREVIEW_KINDS:
            return dataclasses.asdict(AttachmentResponse.from_descriptor(item))
    return None


def reply_preview(message, *, cleared_at=None, cut_seq=None) -> dict | None:
    """The quote ``message`` draws, or ``None``.

    ``None`` when ``message`` replies to nothing, when its original is gone
    from the table or (defensively) in another conversation, and when the
    original is at or before ``cleared_at`` — the reader's own mark, which
    bounds a quote as it bounds the history (:func:`services.visible_messages`)
    — or changed after ``cut_seq``, where the reader was cut off: the quote
    would be of the text it has now.
    Whether ``message`` itself may show a quote (it is not a tombstone, not
    hidden from the reader) is the caller's decision.
    """
    if message.reply_to_id is None:
        return None
    original = message.reply_to
    if original is None or original.conversation_id != message.conversation_id:
        return None
    if cleared_at is not None and original.created_at <= cleared_at:
        return None
    if cut_seq is not None and original.rev_seq > cut_seq:
        return None
    from . import services
    from .models import ReplyState

    state = reply_state(original)
    live = state == ReplyState.LIVE
    types, count = services.last_line_attachments(
        attachments=original.attachments, deleted=not live
    )
    text = services.preview_of(
        services.drawn_last_line(
            kind=original.kind, body=original.body or "", deleted=not live
        )
    )
    return {
        "id": str(original.pk),
        "seq": original.seq,
        "kind": original.kind,
        "state": str(state),
        "text": text or "",
        "sender_id": str(original.sender_id) if original.sender_id else None,
        "attachment_types": list(types),
        "attachment_count": count,
        "thumbnail": _thumbnail(original) if live else None,
    }


__all__ = ["THUMBNAIL_PREVIEW_KINDS", "reply_preview", "reply_state"]
