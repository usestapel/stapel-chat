"""Membership removal revokes the open subscription, whatever removed it.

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

from .models import ConversationKind, ConversationParticipant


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
