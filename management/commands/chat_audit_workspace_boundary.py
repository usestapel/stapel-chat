"""Count the conversations that reach across the workspace boundary.

    python manage.py chat_audit_workspace_boundary [--verbose]

Read-only. A direct thread is counted when its two people share no active
workspace, a group when a participant shares none with its owner, a support thread when an operator is not an active member of
``SUPPORT_WORKSPACE_ID``. Groups for which no owner can be derived (read-only
under the rule) are counted separately, whether or not the rule is on. Threads of a kind missing from ``CHAT_KINDS`` are
counted too. ``--verbose`` prints the conversation ids. Nothing is
deleted or changed: the threads stay readable up to where the rule cuts them.
"""
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = (
        "Count direct, group and support conversations whose participants the "
        "workspace boundary separates. Read-only."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--verbose", action="store_true",
            help="Print the id of every conversation counted.",
        )

    def handle(self, *args, **options):
        from ... import boundary

        self._print(self._disabled_kinds(), options["verbose"])
        self._print(self._undecidable(), options["verbose"])
        reason = boundary.unaskable_reason()
        if reason and not boundary.boundary_on():
            self.stdout.write(f"People were not compared: {reason}")
            return
        if reason:
            raise CommandError(f"workspace membership cannot be asked: {reason}")
        try:
            found = self._scan()
        except boundary.WorkspaceCheckUnavailable as exc:
            raise CommandError(f"workspace membership was not answered: {exc}") from exc
        self._print(found, options["verbose"])
        if not boundary.rule_applies():
            self.stdout.write(
                "The shared-workspace rule is not in force here "
                "(WORKSPACE_BOUNDARY, DIRECT_MESSAGE_AUTHORIZER): these "
                "conversations are not cut off."
            )

    def _print(self, found: dict, verbose: bool) -> None:
        for name, (ids, total) in found.items():
            self.stdout.write(f"{name}: {len(ids)} of {total}")
            if verbose:
                for pk in ids:
                    self.stdout.write(f"  {pk}")

    def _disabled_kinds(self) -> dict:
        from ...gate import disabled_kinds
        from ...models import Conversation, Membership

        explicit = Conversation.objects.filter(membership=Membership.EXPLICIT)
        total = explicit.count()
        return {
            f"{kind} threads, a kind not in CHAT_KINDS": (
                list(explicit.filter(kind=kind).order_by("created_at")
                     .values_list("pk", flat=True)),
                total,
            )
            for kind in disabled_kinds()
        }

    def _undecidable(self) -> dict:
        from ...cutoff import derive_owner
        from ...models import Conversation, ConversationKind, Membership

        groups = Conversation.objects.filter(
            kind=ConversationKind.GROUP, membership=Membership.EXPLICIT
        )
        unnamed = groups.filter(owner__isnull=True).values_list("pk", flat=True)
        return {
            "groups without a derivable owner": (
                [pk for pk in unnamed.iterator() if derive_owner(pk) is None],
                groups.count(),
            )
        }

    def _scan(self) -> dict:
        from ... import boundary
        from ...cutoff import owner_of
        from ...models import Conversation, ConversationKind, Membership, ParticipantRole

        explicit = Conversation.objects.filter(membership=Membership.EXPLICIT)

        def rows(kind):
            qs = explicit.filter(kind=kind).prefetch_related("participants")
            return qs.order_by("created_at").iterator(chunk_size=500)

        direct, groups, support = [], [], []
        met: dict = {}
        totals = dict.fromkeys(ConversationKind.values, 0)
        for conv in rows(ConversationKind.DIRECT):
            totals[conv.kind] += 1
            people = sorted(str(p.user_id) for p in conv.participants.all())
            if len(people) == 2:
                met.setdefault(people[0], {}).setdefault(people[1], []).append(conv.pk)
        # One question per person, not one per thread.
        for person, others in met.items():
            for other in boundary.outside(boundary.DIRECT_WRITE, person, others):
                direct += others[other]
        for conv in rows(ConversationKind.GROUP):
            totals[conv.kind] += 1
            owner = owner_of(conv)
            if owner is not None and boundary.outside(
                boundary.GROUP_MEMBERS, owner,
                [p.user_id for p in conv.participants.all()],
            ):
                groups.append(conv.pk)
        for conv in rows(ConversationKind.SUPPORT):
            totals[conv.kind] += 1
            operators = [
                p.user_id for p in conv.participants.all()
                if p.role == ParticipantRole.OPERATOR
            ]
            if operators and boundary.support_ruled() and boundary.not_support(operators):
                support.append(conv.pk)
        return {
            "direct threads between people with no shared workspace": (
                direct, totals[ConversationKind.DIRECT]),
            "groups with a participant outside the owner's workspaces": (
                groups, totals[ConversationKind.GROUP]),
            "support threads with an operator outside SUPPORT_WORKSPACE_ID": (
                support, totals[ConversationKind.SUPPORT]),
        }
