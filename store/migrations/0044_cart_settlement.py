from django.db import migrations, models
from django.db.models.functions import Now
from django.utils import timezone


class Migration(migrations.Migration):
    dependencies = [("store", "0043_customer_dispatch")]
    operations = [
        migrations.AddField(
            model_name="order", name="settlement_rate",
            field=models.DecimalField(max_digits=5, decimal_places=3, null=True, blank=True),
        ),
        migrations.AddField(
            model_name="cartitem", name="started_at",
            field=models.DateTimeField(default=timezone.now, db_default=Now()),
        ),
        migrations.AddField(
            model_name="order", name="settlement_payable",
            field=models.DecimalField(max_digits=24, decimal_places=2, null=True, blank=True),
        ),
        migrations.AddField(
            model_name="order", name="settlement_paid",
            field=models.DecimalField(max_digits=24, decimal_places=2, null=True, blank=True),
        ),
        migrations.AddField(
            model_name="order", name="settlement_revision",
            field=models.PositiveIntegerField(null=True, blank=True),
        ),
    ]
