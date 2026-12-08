"""A date-and-time key column now goes into a finding's row key in UTC ("2026-01-01 00:00:00+00"),
not in the site's local time ("2026-01-01 05:30:00+05:30"). Rewrite the saved keys, so the next
run finds the same rows again instead of clearing every finding and opening it as new."""

import logging

import duckdb
from django.db import migrations

logger = logging.getLogger(__name__)

SEPARATOR = " | "
TO_UTC = "SELECT CAST(timezone('UTC', CAST(? AS TIMESTAMPTZ)) AS VARCHAR) || '+00'"


def _new_key(duck, key: str, datetime_parts: set[int], part_count: int) -> str | None:
    parts = key.split(SEPARATOR)
    if len(parts) != part_count:  # a group key (e.g. a missing number) or a key with " | " in it
        return None
    try:
        for position in datetime_parts:
            if parts[position]:
                parts[position] = duck.execute(TO_UTC, [parts[position]]).fetchone()[0]
    except duckdb.Error:
        return None
    return SEPARATOR.join(parts)


def keys_to_utc(apps, schema_editor):
    dataset_model = apps.get_model("findata", "Dataset")
    finding_model = apps.get_model("findata", "Finding")
    datasets = dataset_model.objects.filter(columns__is_key=True, columns__data_type="datetime")
    with duckdb.connect(":memory:") as duck:
        for dataset in datasets.distinct():
            keys = [column.data_type for column in dataset.columns.all() if column.is_key]
            if dataset.kind == "snapshot":  # periodic reports start the key with the as-of date
                keys.insert(0, "date")
            datetime_parts = {number for number, kind in enumerate(keys) if kind == "datetime"}
            for rule_id in dataset.rules.values_list("pk", flat=True):
                findings = list(finding_model.objects.filter(rule_id=rule_id))
                taken = {item.row_key for item in findings}
                for item in findings:
                    new = _new_key(duck, item.row_key, datetime_parts, len(keys))
                    if new is None or new == item.row_key or new in taken:
                        continue
                    taken.discard(item.row_key)
                    taken.add(new)
                    item.row_key = new
                    item.save(update_fields=["row_key"])
            logger.info("Finding keys of %s moved to UTC", dataset.name)


class Migration(migrations.Migration):
    dependencies = [("findata", "0016_no_waive")]

    operations = [migrations.RunPython(keys_to_utc, migrations.RunPython.noop)]
