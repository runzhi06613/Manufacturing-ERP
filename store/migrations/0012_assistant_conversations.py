import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("store", "0011_feedback_threads"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="AssistantConversation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("workspace", models.CharField(choices=[("factory", "工厂端"), ("customer", "客户端")], max_length=8)),
                ("turns", models.JSONField(blank=True, default=list)),
                ("revision", models.PositiveBigIntegerField(default=0)),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                           related_name="assistant_conversations", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("user", "workspace"), name="assistant_conversation_per_workspace"),
                    models.CheckConstraint(condition=models.Q(workspace__in=["factory", "customer"]),
                                           name="assistant_workspace_valid"),
                ],
            },
        ),
    ]
