from django.db import migrations, models


CURRENCIES = [("CNY", "人民币"), ("USD", "美元")]


class Migration(migrations.Migration):
    dependencies = [("store", "0013_assistant_history")]

    operations = [
        migrations.AddField(
            model_name="product",
            name="currency",
            field=models.CharField(choices=CURRENCIES, db_default="CNY", default="CNY", max_length=3, verbose_name="币种"),
        ),
        migrations.AddField(
            model_name="order",
            name="currency",
            field=models.CharField(choices=CURRENCIES, db_default="CNY", default="CNY", max_length=3, verbose_name="币种"),
        ),
        migrations.AddConstraint(
            model_name="product",
            constraint=models.CheckConstraint(condition=models.Q(currency__in=["CNY", "USD"]), name="product_currency_valid"),
        ),
        migrations.AddConstraint(
            model_name="order",
            constraint=models.CheckConstraint(condition=models.Q(currency__in=["CNY", "USD"]), name="order_currency_valid"),
        ),
    ]
