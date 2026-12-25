from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("store", "0045_product_discount"), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(
            name="CustomerDiscount",
            fields=[
                ("customer", models.OneToOneField(on_delete=models.CASCADE, primary_key=True, serialize=False,
                                                 to=settings.AUTH_USER_MODEL)),
                ("percent", models.DecimalField(decimal_places=2, max_digits=5, verbose_name="客户默认折扣（减免 %）")),
            ],
            options={"constraints": [
                models.CheckConstraint(condition=models.Q(percent__gt=0, percent__lte=100),
                                       name="customer_discount_valid"),
            ]},
        ),
    ]
