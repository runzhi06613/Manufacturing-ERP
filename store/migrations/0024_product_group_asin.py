import re
from collections import defaultdict

from django.db import migrations, models
from django.db.models.functions import Lower


def populate_group_asins(apps, schema_editor):
    groups = apps.get_model("store", "ProductGroup").objects.using(schema_editor.connection.alias)
    variants = apps.get_model("store", "Product").objects.using(schema_editor.connection.alias)
    codes_by_group, groups_by_code = defaultdict(set), defaultdict(set)
    for group_id, value in variants.exclude(asin__isnull=True).values_list("group_id", "asin").iterator():
        asin = value.strip().upper()
        if not asin:
            continue
        codes_by_group[group_id].add(asin)
        groups_by_code[asin].add(group_id)
    changes = []
    for group_id, codes in codes_by_group.items():
        if len(codes) != 1:
            continue
        asin = next(iter(codes))
        if len(groups_by_code[asin]) == 1 and re.fullmatch(r"[A-Z0-9]{10}", asin):
            changes.append(groups.model(pk=group_id, asin=asin))
    groups.bulk_update(changes, ["asin"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [("store", "0023_receipt_draft_source_photo")]

    operations = [
        migrations.AddField(
            model_name="productgroup", name="asin",
            field=models.CharField("ASIN", max_length=10, blank=True, default="", db_default=""),
        ),
        migrations.AlterField(
            model_name="product", name="asin",
            field=models.CharField("ASIN", max_length=10, unique=True, blank=True, null=True),
        ),
        migrations.RunPython(populate_group_asins, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="productgroup",
            constraint=models.UniqueConstraint(
                Lower("asin"), condition=~models.Q(asin=""), name="product_group_asin_ci_unique",
            ),
        ),
        migrations.SeparateDatabaseAndState(state_operations=[
            migrations.RenameField(model_name="product", old_name="asin", new_name="legacy_asin"),
            migrations.AlterField(
                model_name="product", name="legacy_asin",
                field=models.CharField("ASIN", max_length=10, unique=True, blank=True, null=True, db_column="asin"),
            ),
        ]),
    ]
