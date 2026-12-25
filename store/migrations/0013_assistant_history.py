import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


def archive_existing_turns(apps, schema_editor):
    database = schema_editor.connection.alias
    conversations = apps.get_model("store", "AssistantConversation").objects.using(database)
    history = apps.get_model("store", "AssistantHistoryEntry").objects.using(database)
    for conversation_id, turns in conversations.values_list("pk", "turns").iterator():
        history.bulk_create(
            history.model(
                conversation_id=conversation_id,
                question=turn["question"],
                answer=turn["answer"],
                sources=turn.get("sources", []),
                answered_at=None,
            )
            for turn in turns[-100:]
        )


class Migration(migrations.Migration):
    dependencies = [
        ("store", "0012_assistant_conversations"),
    ]

    operations = [
        migrations.CreateModel(
            name="AssistantHistoryEntry",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("question", models.TextField()),
                ("answer", models.TextField()),
                ("sources", models.JSONField(blank=True, default=list)),
                ("answered_at", models.DateTimeField(blank=True, default=django.utils.timezone.now, null=True)),
                ("conversation", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                                   related_name="history_entries",
                                                   to="store.assistantconversation")),
            ],
            options={
                "ordering": (models.OrderBy(models.F("answered_at"), descending=True, nulls_last=True), "-pk"),
            },
        ),
        migrations.RunPython(archive_existing_turns, reverse_code=migrations.RunPython.noop),
    ]
