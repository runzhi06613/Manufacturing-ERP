from django.db import migrations, models


def bound_lock_wait(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("SET LOCAL lock_timeout = '450ms'")


class Migration(migrations.Migration):
    dependencies = [("store", "0046_customer_discount")]

    operations = [
        migrations.RunPython(bound_lock_wait, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="orderevent",
            constraint=models.UniqueConstraint(
                fields=("order", "kind"), condition=~models.Q(kind__in=("transit", "unship", "correct")),
                name="one_event_per_order_stage_v2",
            ),
        ),
        migrations.RemoveConstraint(model_name="orderevent", name="one_event_per_order_stage"),
        migrations.AlterField(
            model_name="orderevent", name="kind",
            field=models.CharField(max_length=10, choices=[
                ("submitted", "客户下单"), ("dispatched", "确认出库"), ("transit", "发货"),
                ("unship", "取消发货"), ("delivery", "核对送达"), ("correct", "修正发货与收货"),
                ("closed", "确认结单"), ("cancelled", "取消订单"),
            ]),
        ),
    ]
