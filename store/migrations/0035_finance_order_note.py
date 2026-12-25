from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("store", "0034_sales_tax_configuration"),
    ]

    operations = [
        migrations.AddField(
            model_name="order",
            name="finance_note",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=500, verbose_name="财务跟进备注",
            ),
        ),
    ]
