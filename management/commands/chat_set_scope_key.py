"""Set ``scope_key`` on conversations that exist.

    python manage.py chat_set_scope_key --to KEY --all [--from KEY] [--apply]
    python manage.py chat_set_scope_key --to KEY --conversation ID [ID ...] [--from KEY] [--apply]

For a host whose ``SCOPE_PROVIDER`` has scopes and whose older conversations
were made without one: ``--from`` is the scope they are in now, empty by
default. KEY is what the provider's ``resolve`` returns; nothing here can check
it. ``--all`` puts every such conversation, support threads and rooms included,
into ONE scope: a host with several names the conversations instead
(``chat_audit_workspace_boundary --verbose`` lists those without a scope).

Without ``--apply`` nothing is written. Repeating it changes nothing. The key
that makes a direct thread the only one of two people in a scope, and a room the
only one about a subject, moves along, so they are found again. Where the scope
already has that thread or room, the conversation is listed with the one in its
way and left as it is: nothing is merged. One in neither scope is listed too.

A room is read by the scope it is in, so moving it changes who reads it. Open
sockets are asked again within ``STAPEL_REALTIME['AUTHORIZE_CACHE_S']``. No event
is emitted. ``-v 2`` prints every conversation. To undo, swap ``--from`` and
``--to``, by ``--conversation`` if the scope had others before.
"""
from collections import Counter

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction

SEPARATOR = "\x1f"


def _sort(conv) -> str:
    from ...models import Membership

    return "room" if conv.membership == Membership.SCOPE else conv.kind


def _moved_key(conv, scope: str):
    """``(field, key)`` that makes ``conv`` unique in ``scope``; ``(None, "")``
    for one that may repeat. The scope is the key's first segment."""
    from ...models import ConversationKind, Membership

    if conv.membership == Membership.SCOPE:
        field = "room_key"
    elif conv.kind == ConversationKind.DIRECT:
        field = "direct_key"
    else:
        return None, ""
    _scope, separator, rest = getattr(conv, field).partition(SEPARATOR)
    return (field, f"{scope}{SEPARATOR}{rest}") if separator else (None, "")


def _holder(conv, key: tuple):
    """The id of another conversation with that key, or ``None``."""
    from ...models import Conversation

    field, value = key
    if field is None:
        return None
    return (
        Conversation.objects.filter(
            **{field: value}, membership=conv.membership, kind=conv.kind
        ).exclude(pk=conv.pk).values_list("pk", flat=True).first()
    )


class Command(BaseCommand):
    help = (
        "Set the scope of conversations that exist, those without one by default. "
        "A dry run unless --apply is given."
    )

    def add_arguments(self, parser):
        parser.add_argument("--to", required=True, metavar="KEY", help="The scope to set.")
        parser.add_argument(
            "--from", default="", metavar="KEY", dest="origin",
            help="The scope they are in now; empty by default.",
        )
        parser.add_argument(
            "--all", action="store_true", help="Every conversation in --from."
        )
        parser.add_argument(
            "--conversation", nargs="+", metavar="ID", help="These conversations only."
        )
        parser.add_argument("--apply", action="store_true", help="Write the change.")

    def handle(self, *args, **options):
        from ...models import Conversation

        to, origin, ids = options["to"], options["origin"], options["conversation"]
        apply = options["apply"]
        longest = Conversation._meta.get_field("scope_key").max_length
        if bool(ids) == options["all"]:
            raise CommandError("say which: --all or --conversation ID [ID ...]")
        if to == origin:
            raise CommandError("--to and --from are the same scope")
        if to != to.strip() or SEPARATOR in to or len(to) > longest:
            raise CommandError(
                f"--to is not a scope key: at most {longest} characters, no space "
                "around it, no separator in it"
            )
        already, elsewhere = 0, []
        if ids:
            chosen = self._named(set(ids))
            already = sum(conv.scope_key == to for conv in chosen)
            elsewhere = [
                f"{conv.pk} {conv.scope_key}" for conv in chosen
                if conv.scope_key not in (to, origin)
            ]
            total = len(chosen)
            wanted = [conv.pk for conv in chosen if conv.scope_key == origin]
        else:
            wanted = list(
                Conversation.objects.filter(scope_key=origin)
                .order_by("created_at", "pk").values_list("pk", flat=True)
            )
            total = len(wanted)
        moved, taken, sorts = [], [], Counter()
        for pk in wanted:
            conv, holder = self._move(pk, origin, to, apply)
            if conv is None:  # deleted, or moved by somebody else, meanwhile
                continue
            if holder:
                taken.append(f"{conv.pk} {holder}")
                continue
            moved.append(f"{conv.pk} {_sort(conv)}")
            sorts[_sort(conv)] += 1
        verb = "given" if apply else "to give"
        self.stdout.write(
            f"conversations {verb} the scope {to!r}: {len(moved)} of {total}"
            f"{'' if apply else ' (dry run, add --apply)'}"
        )
        if moved:
            order = ("direct", "group", "support", "room")
            self.stdout.write(
                "  " + ", ".join(f"{name} {sorts[name]}" for name in order if sorts[name])
            )
        if options["verbosity"] > 1:
            self._list(moved)
        if already:
            self.stdout.write(f"in the scope already: {already}")
        self.stdout.write(
            "skipped, the scope has a conversation of the same people or subject: "
            f"{len(taken)}"
        )
        self._list(taken)
        if elsewhere:
            self.stdout.write(f"skipped, in a scope other than {origin!r}: {len(elsewhere)}")
            self._list(elsewhere)

    def _list(self, lines) -> None:
        for line in lines:
            self.stdout.write(f"  {line}")

    def _named(self, ids: set) -> list:
        from ...models import Conversation

        try:
            found = list(
                Conversation.objects.filter(pk__in=ids).order_by("created_at", "pk")
            )
        except (ValidationError, ValueError) as exc:
            raise CommandError("--conversation takes conversation ids") from exc
        missing = {str(i).lower() for i in ids} - {str(conv.pk) for conv in found}
        if missing:
            raise CommandError(f"no such conversation: {', '.join(sorted(missing))}")
        return found

    def _move(self, pk, origin: str, to: str, apply: bool):
        """``(conversation, id of the one in its way)``."""
        from ...models import Conversation

        with transaction.atomic():
            rows = Conversation.objects.filter(pk=pk, scope_key=origin)
            conv = (rows.select_for_update() if apply else rows).first()
            if conv is None:
                return None, None
            key = _moved_key(conv, to)
            holder = _holder(conv, key)
            if holder or not apply:
                return conv, holder
            values = {"scope_key": to}
            if key[0]:
                values[key[0]] = key[1]
            try:
                with transaction.atomic():
                    # Not save(): updated_at orders everybody's list.
                    Conversation.objects.filter(pk=pk).update(**values)
            except IntegrityError:  # opened there since the look above
                return conv, _holder(conv, key) or "unknown"
            return conv, None
