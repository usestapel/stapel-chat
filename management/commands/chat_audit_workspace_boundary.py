"""Count the conversations the workspace boundary and the kind settings close.

    python manage.py chat_audit_workspace_boundary [--verbose]

Read-only; run it with ``WORKSPACE_BOUNDARY=off`` before the rule goes on.
Counted: direct threads whose two people share no active workspace, groups with
a participant who shares none with the owner, support threads with an operator
who is not an active member of ``SUPPORT_WORKSPACE_ID``; groups nobody can be
the owner of, or whose owner is in no workspace (read-only under the rule); groups whose owner the library derived
instead of storing at creation; rooms whose subject type is not registered
(closed to every reader); threads of a kind missing from ``CHAT_KINDS``;
conversations with an empty ``scope_key``, all of them where the project has one
global scope (``chat_set_scope_key`` sets one).

``--verbose`` prints the conversation ids, for a derived owner the user id, and
for a group nobody can be the owner of its earliest participant, usually who made
it. Name an owner with ``chat_transfer_group_ownership``. Conversations without a
scope are listed where ``SCOPE_PROVIDER`` has a ``filter`` of its own.
"""
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = (
        "Count the direct, group and support conversations and the rooms that "
        "the workspace boundary, CHAT_KINDS or an unregistered subject type "
        "closes. Read-only."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--verbose", action="store_true",
            help="Print the id of every conversation counted.",
        )

    def handle(self, *args, **options):
        from ... import boundary

        self._print(self._disabled_kinds(), options["verbose"])
        self._print(self._unregistered_rooms(), options["verbose"])
        self._print(self._unscoped(), options["verbose"] and self._has_scopes())
        try:
            self._print(self._owners(), options["verbose"])
            reason = boundary.unaskable_reason()
            if reason and not boundary.boundary_on():
                self.stdout.write(f"People were not compared: {reason}")
                return
            if reason:
                raise CommandError(f"workspace membership cannot be asked: {reason}")
            found = self._scan()
        except boundary.WorkspaceCheckUnavailable as exc:
            raise CommandError(f"workspace membership was not answered: {exc}") from exc
        self._print(found, options["verbose"])
        if not boundary.boundary_on():
            self.stdout.write(
                "The workspace boundary is off here (WORKSPACE_BOUNDARY): these "
                "conversations are not cut off."
            )
        elif not boundary.rule_applies():
            self.stdout.write(
                "Direct threads follow this project's own DIRECT_MESSAGE_AUTHORIZER, "
                "not the workspace boundary."
            )

    def _print(self, found: dict, verbose: bool) -> None:
        for name, (ids, total) in found.items():
            self.stdout.write(f"{name}: {len(ids)} of {total}")
            if verbose:
                for line in ids:
                    self.stdout.write(f"  {line}")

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

    def _unregistered_rooms(self) -> dict:
        from ...access import unregistered_rooms
        from ...models import Conversation, Membership

        closed = unregistered_rooms(Conversation.objects.all()).order_by("created_at")
        return {
            "rooms of a subject type that is not registered, closed to every reader": (
                [f"{pk} {name}" for pk, name in closed.values_list("pk", "subject_type")],
                Conversation.objects.filter(membership=Membership.SCOPE).count(),
            )
        }

    def _has_scopes(self) -> bool:
        from ...conf import chat_settings
        from ...scope import DefaultScopeProvider

        provider = chat_settings.SCOPE_PROVIDER
        return getattr(provider, "filter", None) is not DefaultScopeProvider.filter

    def _unscoped(self) -> dict:
        from ...models import Conversation, Membership

        rows = Conversation.objects.filter(scope_key="").order_by("created_at")
        return {
            "conversations with an empty scope_key": (
                [
                    f"{pk} {'room' if membership == Membership.SCOPE else kind}"
                    for pk, kind, membership in rows.values_list("pk", "kind", "membership")
                ],
                Conversation.objects.count(),
            )
        }

    def _groups(self):
        from ...models import Conversation, ConversationKind, Membership

        return Conversation.objects.filter(
            kind=ConversationKind.GROUP, membership=Membership.EXPLICIT
        )

    def _owners(self) -> dict:
        from ...cutoff import derive_owner, ownerless
        from ...models import ConversationParticipant

        groups, none, derived = self._groups(), [], []
        missing = ownerless(groups).order_by("created_at")
        for pk in missing.values_list("pk", flat=True).iterator():
            owner = derive_owner(pk)
            if owner is None:
                first = (
                    ConversationParticipant.objects.filter(conversation_id=pk)
                    .order_by("created_at", "pk").values_list("user_id", flat=True).first()
                )
                none.append(f"{pk} earliest participant {first}")
            else:
                derived.append(f"{pk} owner {owner}")
        kept = groups.filter(owner_derived=True).exclude(pk__in=missing.values("pk"))
        derived += [
            f"{pk} owner {owner}"
            for pk, owner in kept.order_by("created_at").values_list("pk", "owner_id")
        ]
        total = groups.count()
        return {
            "groups without a derivable owner": (none, total),
            "groups whose owner was derived, not stored at creation": (derived, total),
        }

    def _scan(self) -> dict:
        from ... import boundary
        from ...cutoff import owner_of
        from ...models import Conversation, ConversationKind, Membership, ParticipantRole

        explicit = Conversation.objects.filter(membership=Membership.EXPLICIT)

        def rows(kind):
            qs = explicit.filter(kind=kind).prefetch_related("participants")
            return qs.order_by("created_at").iterator(chunk_size=500)

        direct, groups, adrift, support = [], [], [], []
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
            if owner is None:
                continue
            if not boundary.active(boundary.GROUP_MEMBERS, [owner]):
                adrift.append(conv.pk)
            elif boundary.outside(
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
            "groups whose owner is in no workspace, read-only until transferred": (
                adrift, totals[ConversationKind.GROUP]),
            "support threads with an operator outside SUPPORT_WORKSPACE_ID": (
                support, totals[ConversationKind.SUPPORT]),
        }
