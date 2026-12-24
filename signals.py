"""What must follow a row out of the table, whatever removed it.

A message or a conversation that is really deleted (the GDPR provider, a guest's
thread folded or dropped by ``user.merged``, the admin, a host's own code, any
cascade) is announced by id, so copies kept outside chat can be dropped.

Membership removal revokes the open subscription.

Leave and GDPR erasure revoked; the admin inline, a guest row folded away by
``user.merged`` and a conversation deleted with its participants did not, so
their sockets kept receiving live frames until reconnect. A ``post_delete``
receiver is the one place every removal path passes through, including the
cascade of a deleted conversation or user.
"""
from __future__ import annotations

from django.db import transaction
from django.db.models.signals import post_delete, pre_save
from django.dispatch import receiver
from django.utils import timezone
from stapel_core.comm import mutate_and_emit

from .models import Conversation, ConversationKind, ConversationParticipant, Message


@receiver(post_delete, sender=Message, dispatch_uid="chat_message_gone")
def announce_message_gone(sender, instance, origin=None, **kwargs):
    """``chat.message.deleted`` for a row that left the table. A tombstone's was
    emitted when it became one. Runs inside the delete's own transaction, before
    the conversation's row goes."""
    from .services import _emit_message_deleted

    if instance.deleted_at is not None:
        return
    # `origin` is what delete() was called on: a cascade needs no query per row.
    whole = isinstance(origin, Conversation) and origin.pk == instance.conversation_id
    conv = origin if whole else instance.conversation
    with mutate_and_emit(savepoint=False) as emit:
        _emit_message_deleted(emit, instance, conv, timezone.now())


@receiver(post_delete, sender=Conversation, dispatch_uid="chat_conversation_gone")
def announce_conversation_gone(sender, instance, **kwargs):
    """``chat.conversation.deleted``, after its messages' own events."""
    merged_into = getattr(instance, "merged_into", None)
    with mutate_and_emit(savepoint=False) as emit:
        emit(
            "chat.conversation.deleted",
            {
                "conversation_id": str(instance.pk),
                "kind": instance.kind,
                "scope_key": instance.scope_key,
                "subject_type": instance.subject_type,
                "subject_key": instance.subject_key,
                "merged_into": str(merged_into) if merged_into else None,
                "deleted_at": timezone.now().isoformat(),
            },
            key=str(instance.pk),
        )


@receiver(post_delete, sender=ConversationParticipant, dispatch_uid="chat_participant_revoke")
def revoke_on_participant_delete(sender, instance, **kwargs):
    from . import realtime

    conversation_id, user_id = instance.conversation_id, instance.user_id
    transaction.on_commit(
        lambda: realtime.revoke_participant(
            conversation_id, user_id, reason=realtime.KICK_REMOVED
        )
    )


@receiver(pre_save, sender=ConversationParticipant, dispatch_uid="chat_participant_unconfirmed")
def start_unconfirmed(sender, instance, **kwargs):
    """A row saved into a group by hand (the admin inline, a host's own code)
    names somebody nobody asked about. They start cut off before the first
    message, and their first read asks (:func:`stapel_chat.cutoff.lift`).
    ``create_group`` has asked already and writes its rows in bulk."""
    from . import cutoff

    if not instance._state.adding or instance.cut_seq is not None:
        return
    conv = instance.conversation
    if instance.user_id == conv.owner_id:
        return  # the anchor itself
    if conv.kind == ConversationKind.GROUP and cutoff.governs(conv):
        instance.cut_seq = 0
        instance.cut_provisional = True
