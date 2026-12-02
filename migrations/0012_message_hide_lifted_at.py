from django.db import migrations, models


class Migration(migrations.Migration):
    """When a message's hide was last lifted, so a redelivered verdict
    decided before it does not hide the message again. Additive, nullable:
    no rewrite, no existing row changes."""

    dependencies = [
        ('chat', '0011_message_moderation'),
    ]

    operations = [
        migrations.AddField(
            model_name='message',
            name='hide_lifted_at',
            field=models.DateTimeField(blank=True, default=None, null=True),
        ),
    ]
