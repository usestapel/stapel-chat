"""Hand a group to another participant, or readmit somebody cut off from it.

    python manage.py chat_transfer_group_ownership --conversation ID --owner USER_ID [--readmit] [--apply]
    python manage.py chat_transfer_group_ownership --conversation ID --readmit USER_ID [--apply]

With the workspace boundary on, a group reaches the people who share a workspace
with its owner. Without ``--apply`` nothing is written. Repeating it changes
nothing. Naming the owner the library derived confirms that choice, and
``chat_audit_workspace_boundary`` stops listing the group.

Somebody whose cut-off is confirmed is refused as an owner, unless ``--readmit``
is given: they then read everything withheld from them. ``--readmit USER_ID``
without ``--owner`` does that for a participant and keeps the owner. The next
message cuts them off again unless they share a workspace with the owner.
"""
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

ACTOR = "chat_transfer_group_ownership"


class Command(BaseCommand):
    help = (
        "Make a participant the owner of a group, or readmit one who is cut off. "
        "A dry run unless --apply is given."
    )

    def add_arguments(self, parser):
        parser.add_argument("--conversation", required=True, help="The group's id.")
        parser.add_argument("--owner", help="The new owner's user id.")
        parser.add_argument(
            "--readmit", nargs="?", const=True, metavar="USER_ID",
            help="Lift a confirmed cut-off: the new owner's, or without --owner "
                 "the one of this participant.",
        )
        parser.add_argument("--apply", action="store_true", help="Write the change.")

    def handle(self, *args, **options):
        from ...models import Conversation
        from ...services import (
            OwnershipRefused,
            readmit_participant,
            transfer_group_ownership,
        )

        owner, readmit = options["owner"], options["readmit"]
        if not owner and (not readmit or readmit is True):
            raise CommandError("name a user: --owner USER_ID or --readmit USER_ID")
        if owner and readmit not in (None, True, owner):
            raise CommandError("--owner and --readmit name different people; run it twice")
        try:
            conv = Conversation.objects.filter(pk=options["conversation"]).first()
        except (ValidationError, ValueError):
            conv = None
        if conv is None:
            raise CommandError("no such conversation")
        try:
            with transaction.atomic():
                if owner:
                    changed = transfer_group_ownership(
                        conversation=conv, new_owner_id=owner,
                        readmit=bool(readmit), actor=ACTOR,
                    )
                else:
                    changed = readmit_participant(
                        conversation=conv, user_id=readmit, actor=ACTOR
                    )
                if not options["apply"]:
                    transaction.set_rollback(True)
        except OwnershipRefused as exc:
            raise CommandError(str(exc)) from exc
        if owner:
            same, done = f"{owner} is the owner already", f"owner {conv.owner_id} -> {owner}"
        else:
            same, done = f"{readmit} is not cut off", f"{readmit} readmitted"
        if not changed:
            self.stdout.write(f"{conv.pk}: {same}, nothing to do")
        elif options["apply"]:
            self.stdout.write(f"{conv.pk}: {done}")
        else:
            self.stdout.write(f"{conv.pk}: {done} (dry run, add --apply)")
