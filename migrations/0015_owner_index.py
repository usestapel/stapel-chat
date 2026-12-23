from django.db import migrations, models


class AddIndexWithoutBlocking(migrations.AddIndex):
    """``AddIndex``, built ``CONCURRENTLY`` on PostgreSQL. (Django's own
    ``AddIndexConcurrently`` cannot be imported without a PostgreSQL driver and
    does not run on SQLite.)"""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            return super().database_forwards(app_label, schema_editor, from_state, to_state)
        model = to_state.apps.get_model(app_label, self.model_name)
        if self.allow_migrate_model(schema_editor.connection.alias, model):
            # A build that was interrupted leaves an invalid index behind.
            schema_editor.remove_index(model, self.index, concurrently=True)
            schema_editor.add_index(model, self.index, concurrently=True)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            return super().database_backwards(app_label, schema_editor, from_state, to_state)
        model = from_state.apps.get_model(app_label, self.model_name)
        if self.allow_migrate_model(schema_editor.connection.alias, model):
            schema_editor.remove_index(model, self.index, concurrently=True)


class Migration(migrations.Migration):
    """The index behind ``Conversation.owner``, apart from 0014 because a
    concurrent build cannot run in a transaction. Safe to run again."""

    atomic = False

    dependencies = [("chat", "0014_owner_and_cut_seq")]

    operations = [
        AddIndexWithoutBlocking(
            model_name="conversation",
            index=models.Index(fields=["owner"], name="chat_conv_owner"),
        ),
    ]
