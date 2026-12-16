"""Deprecated alias of stapel-core's ``cdn_claims_sync`` for chat messages.

    python manage.py chat_backfill_cdn_refs [--limit N] [--dry-run]

Since 0.18.0 ``Message.attachments`` is a ``CdnRefListField`` and the claim
is re-asserted by the one generic pass,
``manage.py cdn_claims_sync --model chat.Message`` (additive, idempotent,
measured when the ``cdn.refs_sync`` Function is reachable). This alias runs
exactly that and prints a deprecation line; it is removed in 0.19.0.
``--limit`` now bounds the rows scanned, not the rows that carry refs.
"""
from django.core.management import call_command
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = (
        "DEPRECATED (removed in 0.19.0): runs "
        "`cdn_claims_sync --model chat.Message`."
    )

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=None,
                            help="At most N messages scanned.")
        parser.add_argument("--dry-run", action="store_true",
                            help="Count what would be asserted; publish nothing.")

    def handle(self, *args, **options):
        self.stderr.write(
            "chat_backfill_cdn_refs is deprecated and will be removed in "
            "stapel-chat 0.19.0; run `manage.py cdn_claims_sync --model chat.Message`."
        )
        argv = ["--model", "chat.Message"]
        if options["limit"] is not None:
            argv += ["--limit", str(options["limit"])]
        if options["dry_run"]:
            argv.append("--dry-run")
        call_command("cdn_claims_sync", *argv, stdout=self.stdout, stderr=self.stderr)
