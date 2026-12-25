from itertools import islice

from django.db import migrations


def group_existing_products(apps, schema_editor):
    Product = apps.get_model("store", "Product")
    ProductGroup = apps.get_model("store", "ProductGroup")
    alias = schema_editor.connection.alias
    batch_size = 500
    products = Product.objects.using(alias).filter(group__isnull=True).order_by("pk")
    rows = products.only("pk", "name").iterator(chunk_size=batch_size)

    while batch := list(islice(rows, batch_size)):
        groups = ProductGroup.objects.using(alias).bulk_create(
            [ProductGroup(name=product.name) for product in batch],
        )
        for product, group in zip(batch, groups, strict=True):
            product.group_id = group.pk
        Product.objects.using(alias).bulk_update(batch, ["group"], batch_size=batch_size)


class Migration(migrations.Migration):
    dependencies = [("store", "0002_product_variants")]

    operations = [migrations.RunPython(group_existing_products, migrations.RunPython.noop)]
