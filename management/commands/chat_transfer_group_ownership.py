"""Hand a group to another participant.

    python manage.py chat_transfer_group_ownership --conversation ID --owner USER_ID [--apply]

With the workspace boundary on, a group reaches the people who share a workspace
with its owner. Without ``--apply`` nothing is written. Repeating it changes
nothing. Naming the owner the library derived confirms that choice, and
``chat_audit_workspace_boundary`` stops listing the group.
"""
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction


class Command(BaseCommand):
    help = (
        "Make a present participant who is not cut off the owner of a group. A dry run "
        "unless --apply is given."
    )

    def add_arguments(self, parser):
        parser.add_argument("--conversation", required=True, help="The group's id.")
        parser.add_argument("--owner", required=True, help="The new owner's user id.")
        parser.add_argument("--apply", action="store_true", help="Write the change.")

    def handle(self, *args, **options):
        from ...models import Conversation
        from ...services import OwnershipRefused, transfer_group_ownership

        try:
            conv = Conversation.objects.filter(pk=options["conversation"]).first()
        except (ValidationError, ValueError):
            conv = None
        if conv is None:
            raise CommandError("no such conversation")
        try:
            with transaction.atomic():
                changed = transfer_group_ownership(
                    conversation=conv, new_owner_id=options["owner"]
                )
                if not options["apply"]:
                    transaction.set_rollback(True)
        except OwnershipRefused as exc:
            raise CommandError(str(exc)) from exc
        was, now = conv.owner_id, options["owner"]
        if not changed:
            self.stdout.write(f"{conv.pk}: {now} is the owner already, nothing to do")
        elif options["apply"]:
            self.stdout.write(f"{conv.pk}: owner {was} -> {now}")
        else:
            self.stdout.write(f"{conv.pk}: owner {was} -> {now} (dry run, add --apply)")
