import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """A group's owner, a participant's ceiling on the journal, and where they
    were last found. Additive: every column is null, no row is rewritten, and
    code that knows none of them keeps writing and keeps deleting users (no
    foreign key constraint). The owner's index is 0015."""

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("chat", "0013_cdn_ref_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="conversation",
            name="owner",
            field=models.ForeignKey(
                blank=True,
                db_constraint=False,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="owned_conversations",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="conversation",
            name="owner_derived",
            field=models.BooleanField(default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="conversationparticipant",
            name="cut_seq",
            field=models.BigIntegerField(blank=True, default=None, null=True),
        ),
        migrations.AddField(
            model_name="conversationparticipant",
            name="cut_provisional",
            field=models.BooleanField(default=None, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="conversationparticipant",
            name="via_workspace",
            field=models.CharField(
                blank=True, default=None, editable=False, max_length=64, null=True
            ),
        ),
    ]
