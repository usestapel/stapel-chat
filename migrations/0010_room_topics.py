from django.db import migrations, models


class Migration(migrations.Migration):
    """Room topic fields. Additive with defaults: every existing room is
    open, listed and unpinned, exactly as it behaved before."""

    dependencies = [
        ('chat', '0009_rooms'),
    ]

    operations = [
        migrations.AddField(
            model_name='conversation',
            name='description',
            field=models.TextField(blank=True, default=''),
        ),
        migrations.AddField(
            model_name='conversation',
            name='state',
            field=models.CharField(choices=[('open', 'Open'), ('closed', 'Closed')], default='open', max_length=16),
        ),
        migrations.AddField(
            model_name='conversation',
            name='hidden_at',
            field=models.DateTimeField(blank=True, default=None, null=True),
        ),
        migrations.AddField(
            model_name='conversation',
            name='pinned',
            field=models.BooleanField(default=False),
        ),
    ]
