"""Waive is gone: a waived row is open again (the next run clears it if it is fixed)."""

from django.db import migrations, models


def reopen_waived(apps, schema_editor):
    finding_model = apps.get_model("findata", "Finding")
    finding_model.objects.filter(status="waived").update(status="open")


class Migration(migrations.Migration):
    dependencies = [("findata", "0015_ai_notes")]

    operations = [
        migrations.RunPython(reopen_waived, migrations.RunPython.noop),
        migrations.RemoveField(model_name="finding", name="waive_reason"),
        migrations.RemoveField(model_name="finding", name="waived_by"),
        migrations.RemoveField(model_name="finding", name="waived_at"),
        migrations.AlterField(
            model_name="finding",
            name="status",
            field=models.CharField(
                choices=[("open", "Open"), ("cleared", "Cleared")], default="open", max_length=8
            ),
        ),
    ]
