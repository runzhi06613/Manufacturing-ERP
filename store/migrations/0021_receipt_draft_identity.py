from hashlib import sha256
from unicodedata import normalize

from django.db import migrations, models


def identify_existing_receipts(apps, schema_editor):
    drafts = apps.get_model("store", "ReceiptDraft").objects.using(schema_editor.connection.alias)
    confirmed = drafts.filter(confirmed_at__isnull=False).order_by("confirmed_at", "pk")
    seen = set()
    pending = []
    for draft in confirmed.only("pk", "source_text").iterator():
        source = " ".join(normalize("NFKC", draft.source_text).casefold().split())
        if not source:
            continue
        key = sha256(f"source:{source}".encode()).hexdigest()
        if key in seen:
            continue
        seen.add(key)
        draft.confirmed_receipt_key = key
        pending.append(draft)
        if len(pending) == 500:
            drafts.bulk_update(pending, ["confirmed_receipt_key"])
            pending.clear()
    drafts.bulk_update(pending, ["confirmed_receipt_key"])


class Migration(migrations.Migration):
    dependencies = [("store", "0020_finance_assistant_workspace")]

    operations = [
        migrations.AddField(
            model_name="receiptdraft", name="receipt_reference",
            field=models.CharField(blank=True, default="", max_length=120),
        ),
        migrations.AddField(
            model_name="receiptdraft", name="confirmed_receipt_key",
            field=models.CharField(blank=True, editable=False, max_length=64, null=True, unique=True),
        ),
        migrations.RunPython(identify_existing_receipts, migrations.RunPython.noop),
    ]
