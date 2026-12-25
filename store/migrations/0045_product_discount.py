from decimal import Decimal

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("store", "0044_cart_settlement")]

    operations = [
        migrations.AddField(
            model_name="product",
            name="discount_kind",
            field=models.CharField(
                blank=True, choices=[("", "无折扣"), ("amount", "固定金额折扣"), ("percent", "百分比折扣")],
                db_default="", default="", max_length=7, verbose_name="折扣方式",
            ),
        ),
        migrations.AddField(
            model_name="product",
            name="discount_value",
            field=models.DecimalField(
                db_default=Decimal("0.00"), decimal_places=2, default=Decimal("0.00"), max_digits=12,
                verbose_name="折扣数值",
            ),
        ),
        migrations.AddConstraint(
            model_name="product",
            constraint=models.CheckConstraint(
                condition=models.Q(discount_kind="", discount_value=0)
                | models.Q(discount_kind="amount", discount_value__gt=0, discount_value__lte=models.F("price"))
                | models.Q(discount_kind="percent", discount_value__gt=0, discount_value__lte=100),
                name="product_discount_valid",
            ),
        ),
    ]
