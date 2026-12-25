from decimal import Decimal

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("store", "0038_product_display_rule")]
    operations = [
        migrations.AddField(
            model_name=name, name="tax_amount",
            field=models.DecimalField(max_digits=24, decimal_places=2,
                                      default=Decimal("0.00"), db_default=Decimal("0.00")),
        ) for name in ("order", "orderline")
    ] + [
        migrations.AddField(model_name="orderline", name="tax_rate",
                            field=models.DecimalField(max_digits=6, decimal_places=3, null=True)),
        migrations.AddField(model_name="orderline", name="discount_share",
                            field=models.DecimalField(max_digits=24, decimal_places=2, null=True)),
    ]
