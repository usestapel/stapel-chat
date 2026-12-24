"""Hand a group to another participant, or readmit somebody cut off from it.

    python manage.py chat_transfer_group_ownership --conversation ID --owner USER_ID [--readmit] [--apply]
    python manage.py chat_transfer_group_ownership --conversation ID --readmit USER_ID [--apply]
    python manage.py chat_transfer_group_ownership --all-unowned --earliest [--apply]

With the workspace boundary on, a group reaches the people who share a workspace
with its owner. Without ``--apply`` nothing is written. Repeating it changes
nothing. Naming the owner the library derived confirms that choice, and
``chat_audit_workspace_boundary`` stops listing the group.

Somebody whose cut-off is confirmed is refused as an owner, unless ``--readmit``
is given: they then read everything withheld from them. ``--readmit USER_ID``
without ``--owner`` does that for a participant and keeps the owner. The next
message cuts them off again unless they share a workspace with the owner.

``--all-unowned --earliest`` is the upgrade step for groups made before an owner
was stored: each goes to its earliest participant, usually who made it. Skipped
and listed, for ``--owner`` one by one: a group whose earliest participant is an
active member of no workspace (it could reach nobody through them), one with no
single earliest participant, and one that shows it had an owner (a stored id that
is gone, a remembered workspace, a confirmed cut-off), where the earliest left
may be an outsider. A group whose owner was erased while the boundary was off
shows nothing and is treated as an old one. A deactivated account that still has
its participant row is seated as well, while workspaces calls it active: name
somebody else with ``--owner``. ``-v 2`` prints every group.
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
        parser.add_argument("--conversation", help="The group's id.")
        parser.add_argument("--owner", help="The new owner's user id.")
        parser.add_argument(
            "--readmit", nargs="?", const=True, metavar="USER_ID",
            help="Lift a confirmed cut-off: the new owner's, or without --owner "
                 "the one of this participant.",
        )
        parser.add_argument(
            "--all-unowned", action="store_true",
            help="Every group made before an owner was stored; takes --earliest.",
        )
        parser.add_argument(
            "--earliest", action="store_true",
            help="With --all-unowned: the owner is the earliest participant.",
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
        if options["all_unowned"] or options["earliest"]:
            if not (options["all_unowned"] and options["earliest"]):
                raise CommandError("--all-unowned and --earliest go together")
            if owner or readmit or options["conversation"]:
                raise CommandError("--all-unowned takes no --conversation, --owner, --readmit")
            return self._seat_all(options["apply"], options["verbosity"] > 1)
        if not options["conversation"]:
            raise CommandError("name a group: --conversation ID")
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

    def _seat_all(self, apply: bool, verbose: bool) -> None:
        from ... import boundary
        from ...cutoff import ownerless
        from ...models import Conversation, ConversationKind, Membership

        reason = boundary.unaskable_reason()
        if reason:
            raise CommandError(f"workspace membership cannot be asked: {reason}")
        groups = Conversation.objects.filter(
            kind=ConversationKind.GROUP, membership=Membership.EXPLICIT
        )
        total, active, seated = groups.count(), {}, []
        homeless, unclear, known = [], [], []
        for conv in list(ownerless(groups).order_by("created_at", "pk")):
            rows = list(
                conv.participants.order_by("created_at", "pk")
                .values_list("user_id", "created_at", "via_workspace", "cut_seq",
                             "cut_provisional")
            )
            if conv.owner_id is not None or any(
                via or (cut is not None and not provisional)
                for _uid, _at, via, cut, provisional in rows
            ):
                known.append(str(conv.pk))
                continue
            if not rows or (len(rows) > 1 and rows[0][1] == rows[1][1]):
                unclear.append(str(conv.pk))
                continue
            first = rows[0][0]
            try:
                if first not in active:
                    active[first] = bool(boundary.active(boundary.GROUP_MEMBERS, [first]))
            except boundary.WorkspaceCheckUnavailable as exc:
                done = len(seated) if apply else 0
                raise CommandError(
                    f"workspace membership was not answered ({exc}); {done} groups were "
                    "given an owner, run it again for the rest"
                ) from exc
            if not active[first]:
                homeless.append(f"{conv.pk} {first}")
            elif not apply or self._seat(conv.pk, first):
                seated.append(f"{conv.pk} {first}")
        verb = "groups given an owner" if apply else "groups to give an owner"
        self.stdout.write(
            f"{verb}: {len(seated)} of {total}{'' if apply else ' (dry run, add --apply)'}"
        )
        if verbose:
            self._list(seated)
        for why, skipped in (
            ("earliest participant is in no workspace", homeless),
            ("no single earliest participant", unclear),
            ("had an owner, name the next one yourself", known),
        ):
            self.stdout.write(f"skipped, {why}: {len(skipped)}")
            self._list(skipped)

    def _list(self, lines) -> None:
        for line in lines:
            self.stdout.write(f"  {line}")

    def _seat(self, conversation_pk, user_id) -> bool:
        """A transfer like any other, unless somebody named an owner meanwhile."""
        from ...models import Conversation
        from ...services import OwnershipRefused, transfer_group_ownership

        with transaction.atomic():
            conv = Conversation.objects.select_for_update().filter(
                pk=conversation_pk, owner__isnull=True
            ).first()
            if conv is None:
                return False
            try:
                return transfer_group_ownership(
                    conversation=conv, new_owner_id=user_id, actor=ACTOR
                )
            except OwnershipRefused:  # their row went, or was cut, meanwhile
                return False
