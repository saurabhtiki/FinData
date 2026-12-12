"""The FinData morning job: tasks for periodic reports, or (standalone) late notices.

    uv run python manage.py findata_daily
    uv run python manage.py findata_daily --date 2026-12-31   (as if it were that day)

Run it every morning, e.g. from Windows Task Scheduler or cron. Running it twice is safe.
"""

from datetime import date

from django.core.management.base import BaseCommand, CommandError

from findata.tasks import run_daily


class Command(BaseCommand):
    help = "Make due tasks for periodic reports, or send late notices (safe to run twice)."

    def add_arguments(self, parser):
        parser.add_argument("--date", help="Run as if today were this day (YYYY-MM-DD).")

    def handle(self, *args, **options):
        today = None
        if options.get("date"):
            try:
                today = date.fromisoformat(options["date"])
            except ValueError as error:
                raise CommandError(
                    f"--date must look like 2026-12-31, not {options['date']!r}."
                ) from error
        counts = run_daily(today)
        self.stdout.write(
            f"FinData daily: {counts['datasets']} report(s) checked, "
            f"{counts['late_notices']} late notice(s), {counts['problems']} problem(s)."
        )
