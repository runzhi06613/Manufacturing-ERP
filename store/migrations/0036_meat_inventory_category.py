from django.db import migrations, models


def add_meat_category(apps, schema_editor):
    categories = apps.get_model("store", "InventoryCategory").objects.using(schema_editor.connection.alias)
    if not categories.filter(name__in=("肉类", "肉類")).update(is_meat=True):
        categories.create(name="肉类", is_meat=True)


class Migration(migrations.Migration):
    dependencies = [("store", "0035_finance_order_note")]

    operations = [
        migrations.AddField(
            model_name="inventorycategory",
            name="is_meat",
            field=models.BooleanField(db_default=False, default=False, verbose_name="肉类分类"),
        ),
        migrations.RunPython(add_meat_category, migrations.RunPython.noop),
    ]
