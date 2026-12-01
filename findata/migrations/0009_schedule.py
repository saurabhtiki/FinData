"""Phase 9: the fixed "how often" choices become a schedule (daily / weekly / monthly, every N).
Each old choice turns into the schedule that expects exactly the same dates."""

from datetime import date

from django.db import migrations, models


def old_to_schedule(how_often: str, year: int) -> dict:
    start = f"{year}-01-01"
    return {
        "daily": {"type": "daily", "every": 1, "start": start},
        "weekdays": {"type": "weekly", "every": 1, "weekdays": [0, 1, 2, 3, 4], "start": start},
        "mon_sat": {"type": "weekly", "every": 1, "weekdays": [0, 1, 2, 3, 4, 5], "start": start},
        "month_end": {"type": "monthly", "every": 1, "day": "end", "start": f"{year}-01-31"},
        "quarter_end": {"type": "monthly", "every": 3, "day": "end", "start": f"{year}-03-31"},
    }.get(how_often, {})


def schedule_to_old(schedule: dict) -> str:
    kind, every = schedule.get("type"), schedule.get("every", 1)
    if kind == "daily" and every == 1:
        return "daily"
    if kind == "weekly" and every == 1 and schedule.get("weekdays") == [0, 1, 2, 3, 4]:
        return "weekdays"
    if kind == "weekly" and every == 1 and schedule.get("weekdays") == [0, 1, 2, 3, 4, 5]:
        return "mon_sat"
    if kind == "monthly" and schedule.get("day") == "end" and every in (1, 3):
        return "month_end" if every == 1 else "quarter_end"
    return "any"  # no old choice matches: the closest safe one


def forwards(apps, schema_editor):
    Dataset = apps.get_model("findata", "Dataset")
    year = date.today().year
    for dataset in Dataset.objects.exclude(how_often="any"):
        dataset.schedule = old_to_schedule(dataset.how_often, year)
        dataset.save(update_fields=["schedule"])


def backwards(apps, schema_editor):
    Dataset = apps.get_model("findata", "Dataset")
    for dataset in Dataset.objects.exclude(schedule={}):
        dataset.how_often = schedule_to_old(dataset.schedule)
        dataset.save(update_fields=["how_often"])


class Migration(migrations.Migration):
    dependencies = [
        ("findata", "0008_upload_odd_choices"),
    ]

    operations = [
        migrations.AddField(
            model_name="dataset",
            name="schedule",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.RunPython(forwards, backwards),
        migrations.RemoveField(
            model_name="dataset",
            name="how_often",
        ),
    ]
