from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("store", "0019_auditevent")]

    operations = [
        migrations.RemoveConstraint(
            model_name="assistantconversation",
            name="assistant_workspace_valid",
        ),
        migrations.AlterField(
            model_name="assistantconversation",
            name="workspace",
            field=models.CharField(
                choices=[("factory", "工厂端"), ("customer", "客户端"), ("finance", "财务端")],
                max_length=8,
            ),
        ),
        migrations.AddConstraint(
            model_name="assistantconversation",
            constraint=models.CheckConstraint(
                condition=models.Q(workspace__in=["factory", "customer", "finance"]),
                name="assistant_workspace_valid",
            ),
        ),
    ]
