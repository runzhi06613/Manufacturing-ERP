import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("store", "0001_initial")]

    operations = [
        migrations.CreateModel(
            name="ProductGroup",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=160, verbose_name="商品名称")),
                ("image", models.FileField(blank=True, upload_to="product-groups/%Y/%m/", verbose_name="商品主图")),
                ("option_names", models.JSONField(blank=True, default=list, verbose_name="规格名称")),
            ],
            options={"ordering": ("name", "pk")},
        ),
        migrations.AddField(
            model_name="product",
            name="group",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT,
                related_name="variants", to="store.productgroup",
            ),
        ),
        migrations.AddField(
            model_name="product",
            name="option_values",
            field=models.JSONField(blank=True, default=list, verbose_name="规格值"),
        ),
        migrations.AddField(
            model_name="orderline",
            name="variant_label",
            field=models.CharField(blank=True, default="", max_length=300, verbose_name="商品规格"),
        ),
    ]
