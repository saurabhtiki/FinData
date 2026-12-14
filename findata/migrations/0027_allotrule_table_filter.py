from django.db import migrations, models


class Migration(migrations.Migration):
    """Phase 36: an allot rule keeps the follow-up table's own filter. Old rules are turned
    into one the first time their report's rules are read (follow_ups.convert_old_rules)."""

    dependencies = [("findata", "0026_follow_ups")]

    operations = [
        migrations.AddField(
            model_name="allotrule",
            name="table_filter",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AlterField(
            model_name="allotrule",
            name="filters",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
