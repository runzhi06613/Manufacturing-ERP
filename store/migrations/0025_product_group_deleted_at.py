from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("store", "0024_product_group_asin")]

    operations = [
        migrations.AddField(
            model_name="productgroup",
            name="deleted_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
    ]
