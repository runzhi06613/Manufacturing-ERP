from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("store", "0041_order_window")]

    operations = [
        migrations.AddField(
            model_name="inventorycategory",
            name="english_name",
            field=models.CharField(blank=True, db_default="", default="", max_length=100, verbose_name="分类英文名"),
        ),
        migrations.AddField(
            model_name="inventorycategory",
            name="is_internal",
            field=models.BooleanField(db_default=False, default=False, verbose_name="仅后台可见"),
        ),
        migrations.AddField(
            model_name="productgroup",
            name="english_name",
            field=models.CharField(blank=True, db_default="", default="", max_length=160, verbose_name="商品英文名"),
        ),
        migrations.AddField(
            model_name="productgroup",
            name="extra_categories",
            field=models.ManyToManyField(blank=True, related_name="extra_groups", to="store.inventorycategory", verbose_name="附加分类"),
        ),
    ]
