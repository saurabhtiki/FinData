"""Dataset definitions. The definitions live in Django's own tables; each dataset's rows live in
a real PostgreSQL table in the company's schema (built by schema_builder), e.g. co_acme.sales."""

from django.core.serializers.json import DjangoJSONEncoder
from django.db import models

from .company import schema_for


class Dataset(models.Model):
    MASTER, TRANSACTION, SNAPSHOT = "master", "transaction", "snapshot"
    KIND_CHOICES = [
        (MASTER, "Master"),
        (TRANSACTION, "Transaction"),
        (SNAPSHOT, "Periodic report"),
    ]
    KIND_HELP = {
        MASTER: "A list that changes slowly, e.g. chart of accounts, debtors, stock items.",
        TRANSACTION: "Day-to-day entries, e.g. sales, purchase, cash / bank vouchers.",
        SNAPSHOT: "A report taken on a date, kept per as-of date for trends, "
        "e.g. receivables, daily trial balance.",
    }

    company_key = models.CharField(max_length=40, db_index=True)
    name = models.CharField(max_length=100)
    table_name = models.CharField(max_length=50)
    kind = models.CharField(max_length=12, choices=KIND_CHOICES, default=MASTER)
    description = models.TextField(blank=True)
    # Periodic reports: which As-of dates are expected (marks missing dates, suggests the next),
    # e.g. {"type": "weekly", "every": 2, "weekdays": [0, 3], "start": "2026-01-05"}.
    # {} = any date. Shape and meaning: periods.py.
    schedule = models.JSONField(default=dict, blank=True)
    # Periodic reports: a host task per expected date (findata/tasks.py), e.g.
    # {"on": true, "owner": "12", "owner_name": "Ravi", "show_before": 3, "due_after": 0,
    #  "since": "2026-12-12"}. {} = never set up.
    task_settings = models.JSONField(default=dict, blank=True)
    # File header -> column name ("" = skip), so next month's file maps itself.
    remembered_mapping = models.JSONField(default=dict, blank=True)
    # Who made it (username; blank before Phase 43). The host may let them change its setup.
    created_by = models.CharField(max_length=150, blank=True)
    # The last database read, for "Pull again": {"kind": "server", "connection": 3,
    # "table": "vouchers", "select": ""} (kind "sqlite" only pre-fills the table pick),
    # or the last API fetch: {"kind": "api", "url": ..., "method": "GET", "body": "",
    # "rows_at": "data.orders"} (never the headers: they hold the key).
    remembered_source = models.JSONField(default=dict, blank=True)
    # Check rows, last upload: sheet name (or "(csv)" for any CSV) -> [header row, bottom rows
    # to skip], e.g. {"Processes": [3, 0]}. The row picker starts there next time.
    remembered_rows = models.JSONField(default=dict, blank=True)
    # Odd cells (N/A in a number column), last answer per column: {"amount": "zero"}.
    # Pre-selected next time; the question is still shown.
    remembered_odd = models.JSONField(default=dict, blank=True)
    # "Add Row ID": a row_id column that numbers itself (1, 2, 3…), for other apps to point at a
    # row. No key: it is the key (uploads only add rows). 2+ key columns: an extra fixed number.
    # Not with a 1-column key: that column already names the row.
    has_row_id = models.BooleanField(default=False)
    # Ask AI (rules): the user's words for columns and other hints, sent with every question,
    # e.g. "Party = customer. Leave out returns (Type = R)". Names only, never data.
    ai_notes = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)  # the definition's last change

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["company_key", "table_name"], name="findata_unique_table_per_company"
            ),
            models.UniqueConstraint(
                fields=["company_key", "name"], name="findata_unique_name_per_company"
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def schema(self) -> str:
        return schema_for(self.company_key)

    @property
    def is_snapshot(self) -> bool:
        return self.kind == self.SNAPSHOT

    @property
    def schedule_text(self) -> str:
        """The expected dates in plain words, e.g. "Every 2 weeks on Mon, Thu (from 05-01-2026)"."""
        from .periods import describe

        return describe(self.schedule)

    def data_columns(self) -> list["DatasetColumn"]:
        """The columns uploads fill (not the follow-up columns typed on screen)."""
        return [column for column in self.columns.all() if not column.is_follow_up]

    def follow_up_columns(self, with_allotted: bool = False) -> list["DatasetColumn"]:
        """Follow-up columns people type on screen (Phase 34), e.g. Remarks, Expected date.
        `with_allotted` adds the automatic "Allotted to" column."""
        return [
            column
            for column in self.columns.all()
            if column.is_follow_up and (with_allotted or column.name != ALLOTTED_TO)
        ]

    @property
    def has_follow_ups(self) -> bool:
        return self.is_snapshot and bool(self.follow_up_columns())

    def match_columns(self) -> list["DatasetColumn"]:
        """How a new date's row finds yesterday's row for the follow-up values: the columns
        ticked "Match on", else the Key columns."""
        ticked = [column for column in self.data_columns() if column.match_on]
        return ticked or self.own_key_columns()

    def own_key_columns(self) -> list["DatasetColumn"]:
        """The columns ticked Key (none when Row ID is the key)."""
        return [column for column in self.columns.all() if column.is_key]

    def key_columns(self) -> list["DatasetColumn"]:
        """What finds one row: the Key columns, or Row ID when no column is ticked Key."""
        own = self.own_key_columns()
        if not own and self.has_row_id:
            return [self.row_id_column()]
        return own

    @property
    def keyed_by_row_id(self) -> bool:
        return self.has_row_id and not self.own_key_columns()

    def row_id_column(self) -> "DatasetColumn":
        """Row ID as an (unsaved) column, so screens can show, sort and filter it."""
        return DatasetColumn(
            id=0,
            dataset=self,
            name=ROW_ID,
            label="Row ID",
            data_type=DatasetColumn.INTEGER,
            is_key=self.keyed_by_row_id,
            required=True,
            help_text="A fixed number FinData gives each row (1, 2, 3…). Other apps can point "
            "to a row by it.",
        )


ROW_ID = "row_id"  # the column "Add Row ID" adds
# Follow-up columns (Phase 34): "Allotted to" is a real column (so Browse, rules and dashboards
# see it); the others are system columns kept next to the data.
ALLOTTED_TO = "allotted_to"
OWNER = "_owner"  # the person's id (the host's user id)
OWNER_BY_HAND = "_owner_by_hand"  # allotted by hand: rules leave it alone, it carries over
RECHECK = "_recheck"  # yesterday's values couldn't be matched safely: please look again
FOLLOW_UP_SYSTEM = (OWNER, OWNER_BY_HAND, RECHECK)


class DatasetColumn(models.Model):
    TEXT, INTEGER, DECIMAL, DATE, DATETIME, BOOLEAN = (
        "text", "integer", "decimal", "date", "datetime", "boolean",
    )  # fmt: skip
    TYPE_CHOICES = [
        (TEXT, "Text"),
        (INTEGER, "Whole number"),
        (DECIMAL, "Decimal"),
        (DATE, "Date"),
        (DATETIME, "Date and time"),
        (BOOLEAN, "Yes / No"),
    ]
    TYPE_HELP = {
        TEXT: "Names, codes, narration. Codes like 00123 stay as typed.",
        INTEGER: "Counts and numbers without decimals, e.g. quantity 12.",
        DECIMAL: "Money, rates, quantities with decimals, stored exactly (no rounding errors).",
        DATE: "A day, e.g. 20-11-2026.",
        DATETIME: "A day and a time, e.g. 20-11-2026 14:30.",
        BOOLEAN: "Yes or No, e.g. Active.",
    }

    dataset = models.ForeignKey(Dataset, on_delete=models.CASCADE, related_name="columns")
    label = models.CharField(max_length=100)
    name = models.CharField(max_length=50)
    data_type = models.CharField(max_length=10, choices=TYPE_CHOICES, default=TEXT)
    decimal_places = models.PositiveSmallIntegerField(default=2)
    is_key = models.BooleanField(default=False)
    required = models.BooleanField(default=False)
    unique = models.BooleanField(default=False)
    references = models.ForeignKey(
        Dataset, null=True, blank=True, on_delete=models.PROTECT, related_name="linked_from"
    )
    help_text = models.CharField(max_length=200, blank=True)
    position = models.PositiveIntegerField(default=0)
    # `choices` makes a text column a pick-list: only these values are taken, on screen and from
    # a file. Phase 34, periodic reports only: a follow-up column is typed on screen (never
    # uploaded), e.g. Remarks. `match_on` (data columns): how a
    # new date's row finds yesterday's row, e.g. Party + Bill no.
    is_follow_up = models.BooleanField(default=False)
    choices = models.JSONField(default=list, blank=True)
    match_on = models.BooleanField(default=False)

    class Meta:
        ordering = ["position", "id"]
        constraints = [
            models.UniqueConstraint(fields=["dataset", "name"], name="findata_unique_column_name")
        ]

    def __str__(self):
        return f"{self.dataset.name} · {self.label}"

    @property
    def type_label(self) -> str:
        if self.choices:
            return f"Pick-list ({', '.join(self.choices)})"
        if self.data_type == self.DECIMAL:
            return f"Decimal ({self.decimal_places} places)"
        return self.get_data_type_display()


class DbConnection(models.Model):
    """A saved database server of one company, e.g. "Tally server". Never the password: it is
    typed for each pull."""

    POSTGRES, MYSQL = "postgres", "mysql"
    KIND_CHOICES = [(POSTGRES, "PostgreSQL"), (MYSQL, "MySQL / MariaDB")]
    DEFAULT_PORTS = {POSTGRES: 5432, MYSQL: 3306}

    company_key = models.CharField(max_length=40, db_index=True)
    name = models.CharField(max_length=100)
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default=POSTGRES)
    host = models.CharField(max_length=255)
    port = models.PositiveIntegerField(default=5432)
    database = models.CharField(max_length=128)
    user = models.CharField(max_length=128)
    require_ssl = models.BooleanField(default=False)
    # Who added it (username; blank before Phase 43): they may change / delete it.
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["company_key", "name"], name="findata_unique_connection_name"
            )
        ]

    def __str__(self):
        return self.name

    @property
    def place(self) -> str:
        """e.g. erp on 192.168.1.20:5432"""
        return f"{self.database} on {self.host}:{self.port}"


class Upload(models.Model):
    """One file uploaded into one dataset. Confirmed uploads are the "batches" of the change log
    (the old / new values themselves live in the company's schema, table _changes)."""

    MAPPING, PREVIEW, DONE, CANCELLED, UNDONE = "mapping", "preview", "done", "cancelled", "undone"
    DRAFT = "draft"  # screen edits not saved yet (Phase 13)
    STATUS_CHOICES = [
        (DRAFT, "Editing on screen"),
        (MAPPING, "Mapping columns"),
        (PREVIEW, "Waiting for confirm"),
        (DONE, "Saved"),
        (CANCELLED, "Cancelled"),
        (UNDONE, "Undone"),
    ]
    ADD_UPDATE, FULL_REFRESH = "add_update", "full_refresh"
    DATES, REMOVE_DATE = "dates", "remove_date"  # periodic reports
    EDITS = "edits"  # rows added, changed or deleted on the Data screen
    MODE_CHOICES = [
        (ADD_UPDATE, "Add / update"),
        (FULL_REFRESH, "Full refresh"),
        (DATES, "Replace dates"),
        (REMOVE_DATE, "Remove dates"),
        (EDITS, "Screen edits"),
    ]
    MODE_HELP = {
        ADD_UPDATE: "Adds new rows and updates changed ones. Rows not in your file are kept. "
        "Use it for monthly files.",
        FULL_REFRESH: "Makes the dataset exactly match your file. Rows not in your file are "
        "deleted. Use it when the file has everything, e.g. a full ledger list.",
        DATES: "Each As-of date in the upload is replaced: rows of that date not in your file are "
        "removed. Other dates are not touched.",
        REMOVE_DATE: "Every row of the chosen As-of date(s) was removed.",
        EDITS: "Rows added, changed or deleted on the Data screen. Only those rows change.",
    }

    FILE, SQLITE, SERVER, API, SCREEN = "file", "sqlite", "server", "api", "screen"
    SOURCE_CHOICES = [
        (FILE, "File"),
        (SQLITE, "SQLite file"),
        (SERVER, "Database server"),
        (API, "API"),
        (SCREEN, "Typed on screen"),
    ]

    dataset = models.ForeignKey(Dataset, on_delete=models.CASCADE, related_name="uploads")
    user = models.CharField(max_length=150, blank=True)
    # The file name, or the connection's name for a server pull, e.g. "Tally server".
    file_name = models.CharField(max_length=255)
    source_kind = models.CharField(max_length=6, choices=SOURCE_CHOICES, default=FILE)
    connection = models.ForeignKey(
        DbConnection, null=True, blank=True, on_delete=models.SET_NULL, related_name="uploads"
    )
    source_table = models.CharField(max_length=255, blank=True)  # e.g. vouchers
    select_sql = models.TextField(blank=True)  # the SELECT that was run
    sheet = models.CharField(max_length=255, blank=True)
    rows_at = models.CharField(
        max_length=255, blank=True
    )  # API: where the rows are, e.g. data.orders
    # Periodic reports: the date picked for the whole file (empty when a file column has it),
    # and per date touched: [{"date": "2026-03-31", "added": 2, "changed": 5, "deleted": 1,
    # "existing": 120}] ("existing" 0 = a new date).
    as_of_date = models.DateField(null=True, blank=True)
    dates = models.JSONField(default=list, blank=True)
    # CSV / Excel: which row has the headers and how many bottom rows to skip, per sheet
    # (the file name for a CSV), e.g. {"Sales": 4}. Empty = first row, skip nothing.
    header_rows = models.JSONField(default=dict, blank=True)
    skip_bottoms = models.JSONField(default=dict, blank=True)
    # What to do with odd cells (N/A, -, nil in a number or date column), per dataset column
    # name: "blank" or "zero". A column not listed keeps today's rule: the row is rejected.
    odd_choices = models.JSONField(default=dict, blank=True)
    mode = models.CharField(max_length=12, choices=MODE_CHOICES, default=ADD_UPDATE)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=MAPPING)
    mapping = models.JSONField(default=dict, blank=True)  # header -> column name used
    # A copy of the recipe that cleaned this upload ({} = a plain upload), to see later how
    # e.g. May was cleaned. The file is then the cleaned output (a CSV).
    recipe_used = models.JSONField(default=dict, blank=True)
    problems = models.JSONField(default=list, blank=True)  # [{"row": 45, "text": "..."}]
    added = models.PositiveIntegerField(default=0)
    changed = models.PositiveIntegerField(default=0)
    deleted = models.PositiveIntegerField(default=0)
    unchanged = models.PositiveIntegerField(default=0)
    existing = models.PositiveIntegerField(default=0)  # rows in the table at preview time
    # Row ID is the key: file rows exactly like a saved row (uploading again adds them twice)
    repeated = models.PositiveIntegerField(default=0)
    # What the preview was worked out against; confirm refuses if either moved on.
    base_upload_id = models.BigIntegerField(null=True, blank=True)
    definition_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    undone_at = models.DateTimeField(null=True, blank=True)
    undone_by = models.CharField(max_length=150, blank=True)

    class Meta:
        ordering = ["-id"]

    def __str__(self):
        return f"{self.dataset.name} · {self.file_name} ({self.status})"

    @property
    def from_database(self) -> bool:
        return self.source_kind in (self.SQLITE, self.SERVER)

    @property
    def stage_table(self) -> str:
        return f"_stage_{self.id}"

    @property
    def preview_table(self) -> str:
        """Every row of the preview with its status (new, changed...), next to the stage table."""
        return f"_preview_{self.id}"

    @property
    def edits_table(self) -> str:
        """Screen edits not saved yet: one line per row (key, add / change / delete, cells)."""
        return f"_edits_{self.id}"

    @property
    def deletes_table(self) -> str:
        """Screen edits under review: the keys of the rows to delete."""
        return f"_drop_{self.id}"

    @property
    def is_screen(self) -> bool:
        return self.source_kind == self.SCREEN

    @property
    def has_changes(self) -> bool:
        return bool(self.added or self.changed or self.deleted)

    @property
    def needs_delete_tick(self) -> bool:
        """Full refresh that deletes more than half the saved rows: ask once more."""
        if self.mode == self.EDITS:  # each deleted row was picked one by one
            return False
        return self.deleted > 0 and self.deleted * 2 > self.existing


class Recipe(models.Model):
    """How a dataset's upload is cleaned in Transform Data before mapping (Phase 10).

    Example: "Monthly salary" fills Salary report from two inputs, "Salary master" (a file) and
    "Attendance" (Tally server, table attendance). `steps` is Transform Data's recipe: its
    tables are named like the inputs' labels, and its one output is what gets loaded.
    One output per recipe for now; several outputs (one per dataset) come later.
    """

    company_key = models.CharField(max_length=40, db_index=True)
    dataset = models.OneToOneField(Dataset, on_delete=models.CASCADE, related_name="recipe")
    # {} until built in Transform Data, then {"tables": [...], "steps": [...], "outputs": [..]}
    steps = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Recipe of {self.dataset.name}"

    @property
    def is_built(self) -> bool:
        return bool(self.steps.get("outputs"))

    @property
    def output(self) -> str:
        outputs = self.steps.get("outputs") or []
        return outputs[0] if outputs else ""

    @property
    def step_count(self) -> int:
        return len(self.steps.get("steps") or [])


class RecipeInput(models.Model):
    """One input of a recipe: a file box, a saved database (password typed per run) or an API."""

    FILE, SERVER, API = "file", "server", "api"
    KIND_CHOICES = [(FILE, "File (CSV / Excel)"), (SERVER, "Database"), (API, "API")]

    recipe = models.ForeignKey(Recipe, on_delete=models.CASCADE, related_name="inputs")
    label = models.CharField(max_length=60)  # the table's name in the recipe
    kind = models.CharField(max_length=6, choices=KIND_CHOICES, default=FILE)
    position = models.PositiveIntegerField(default=0)
    # File: remembered from the last run; asked again when they don't fit the new file.
    sheet = models.CharField(max_length=255, blank=True)
    header_row = models.PositiveIntegerField(null=True, blank=True)  # None = first row
    skip_bottom = models.PositiveIntegerField(default=0)
    # False until the user has picked the rows once on the row picker (month 1).
    rows_checked = models.BooleanField(default=False)
    # Odd cells in a mostly-number / date column, per column: {"Days": "blank"}
    # ("blank", "zero" or "keep"). Applied every month; a newly odd column is asked.
    odd_choices = models.JSONField(default=dict, blank=True)
    # Database: a saved connection and a table or own SELECT.
    connection = models.ForeignKey(
        DbConnection, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    source_table = models.CharField(max_length=255, blank=True)
    own_query = models.TextField(blank=True)
    # API: never the headers (they hold the key); typed per run when needed.
    url = models.CharField(max_length=2000, blank=True)
    method = models.CharField(max_length=4, default="GET")
    body = models.TextField(blank=True)
    rows_at = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["position", "id"]
        constraints = [
            models.UniqueConstraint(fields=["recipe", "label"], name="findata_unique_input_label")
        ]

    def __str__(self):
        return self.label

    @property
    def source_text(self) -> str:
        """e.g. "Tally server › attendance", "GET https://…", "File"."""
        if self.kind == self.SERVER:
            name = self.connection.name if self.connection else "(connection removed)"
            return f"{name} › {self.source_table or 'own query'}"
        if self.kind == self.API:
            return f"{self.method} {self.url}"
        return "File" + (f" · sheet {self.sheet}" if self.sheet else "")


class Rule(models.Model):
    """A saved check on one dataset (Phase 17).

    Error: a hard condition is broken, e.g. "Cash balance is below zero".
    Flag: a soft alert that something may be wrong, e.g. "Top 5 sales with a low margin".
    """

    ERROR, FLAG = "error", "flag"
    KIND_CHOICES = [(ERROR, "Error"), (FLAG, "Flag")]
    KIND_HELP = {
        ERROR: "A rule that must hold, e.g. cash balance below zero. A broken rule is a mistake.",
        FLAG: "A warning that something may be wrong, e.g. top 5 sales with a low margin.",
    }
    NEVER, OK, FAILED, FOUND = "never", "ok", "failed", "found"
    STATUS_CHOICES = [
        (NEVER, "Not run yet"),
        (OK, "Nothing found"),
        (FAILED, "Could not run"),
        (FOUND, "Rows found"),
    ]

    company_key = models.CharField(max_length=40, db_index=True)
    dataset = models.ForeignKey(Dataset, on_delete=models.CASCADE, related_name="rules")
    kind = models.CharField(max_length=5, choices=KIND_CHOICES, default=ERROR)
    name = models.CharField(max_length=200)
    prompt = models.TextField(blank=True)  # the user's words, when written with Ask AI
    sql = models.TextField()  # SELECT returning one row per broken row; may use $settings
    explanation = models.TextField(blank=True)
    settings = models.JSONField(default=dict, blank=True)  # {"limit": 0}
    # A ready-made check: its kind and filled form, so the rule opens as that form again.
    check_kind = models.CharField(max_length=30, blank=True)
    check_form = models.JSONField(default=dict, blank=True)
    version = models.PositiveIntegerField(default=1)
    active = models.BooleanField(default=True)
    auto_run = models.BooleanField(default=True)  # False = only when "Run now" is pressed
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=NEVER)
    last_message = models.TextField(blank=True)  # why it could not run
    last_run_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["kind", "name"]
        constraints = [
            models.UniqueConstraint(fields=["dataset", "name"], name="findata_rule_name_unique")
        ]

    def __str__(self):
        return f"{self.get_kind_display()}: {self.name}"


class RuleRun(models.Model):
    """One run of a rule: what it found, and what started it."""

    MANUAL, AFTER_LOAD = "manual", "after_load"
    TRIGGER_CHOICES = [(MANUAL, "Run now"), (AFTER_LOAD, "After a data change")]

    rule = models.ForeignKey(Rule, on_delete=models.CASCADE, related_name="runs")
    trigger = models.CharField(max_length=10, choices=TRIGGER_CHOICES, default=MANUAL)
    upload = models.ForeignKey(
        Upload, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    started_at = models.DateTimeField(auto_now_add=True)
    seconds = models.FloatField(default=0)
    ok = models.BooleanField(default=True)
    message = models.TextField(blank=True)
    found = models.PositiveIntegerField(default=0)  # rows broken in this run
    opened = models.PositiveIntegerField(default=0)  # new ones
    cleared = models.PositiveIntegerField(default=0)  # fixed since the last run

    class Meta:
        ordering = ["-started_at"]


class Finding(models.Model):
    """One broken row found by a rule (an error, or a flag, as the rule's kind says)."""

    OPEN, CLEARED = "open", "cleared"
    STATUS_CHOICES = [(OPEN, "Open"), (CLEARED, "Cleared")]

    rule = models.ForeignKey(Rule, on_delete=models.CASCADE, related_name="findings")
    row_key = models.CharField(max_length=500)  # the row's key (or row id) in the dataset
    message = models.TextField(blank=True)
    details = models.TextField(blank=True)
    amount = models.FloatField(null=True, blank=True)
    row_data = models.JSONField(default=dict, blank=True)  # copy of the row, refreshed each run
    status = models.CharField(max_length=8, choices=STATUS_CHOICES, default=OPEN)
    first_seen = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(null=True, blank=True)
    cleared_at = models.DateTimeField(null=True, blank=True)
    # Approval (Phase 32), through the host's APPROVAL hooks. "" = none (rejected, returned,
    # withdrawn and dropped approvals go back to "", with a note saying what happened).
    WAITING, APPROVED = "waiting", "approved"
    APPROVAL_CHOICES = [("", "None"), (WAITING, "Waiting"), (APPROVED, "Approved")]
    approval = models.CharField(max_length=8, choices=APPROVAL_CHOICES, default="", blank=True)
    approval_note = models.CharField(max_length=500, blank=True)  # "Approved by Amit: OK"
    approval_link = models.CharField(max_length=500, blank=True)  # the request in the host
    approval_by = models.CharField(max_length=150, blank=True)  # who sent it
    approval_reason = models.TextField(blank=True)
    approval_at = models.DateTimeField(null=True, blank=True)  # when sent
    approved_row = models.JSONField(null=True, blank=True)  # the row copy the approver saw

    class Meta:
        ordering = ["rule", "row_key"]
        constraints = [
            models.UniqueConstraint(fields=["rule", "row_key"], name="findata_finding_unique")
        ]
        indexes = [models.Index(fields=["rule", "status"], name="findata_finding_status")]


class Workspace(models.Model):
    """Saved Transform work of a company (Phase 21), e.g. "Bank recon". Its versions hold the
    data; one person edits at a time (the lock), everyone else reads."""

    company_key = models.CharField(max_length=40, db_index=True)
    name = models.CharField(max_length=100)
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    changed_by = models.CharField(max_length=150, blank=True)
    changed_at = models.DateTimeField(null=True, blank=True)  # the last save
    # The edit lock: who holds it, from which browser (a hash of its session), last click.
    lock_by = models.CharField(max_length=150, blank=True)
    lock_session = models.CharField(max_length=64, blank=True)
    lock_at = models.DateTimeField(null=True, blank=True)
    # Ask AI (Phase 25): the users' notes for the AI, added after its built-in rules.
    ai_notes = models.TextField(blank=True)
    ai_notes_by = models.CharField(max_length=150, blank=True)  # who last changed them
    # 🎨 Dashboard style (Phase 27): the house style written into the dashboard kit's README
    dashboard_style = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                models.functions.Lower("name"), "company_key", name="findata_unique_workspace"
            )
        ]

    def __str__(self):
        return self.name

    @property
    def current(self) -> "WorkspaceVersion | None":
        return self.versions.filter(is_current=True).first()


class WorkspaceVersion(models.Model):
    """One period of a workspace, e.g. "March". Its input tables are in a DuckDB file
    (WORKSPACE_DIR/co_acme/ws12/v1.duckdb); the steps, rules and notes are in `state`."""

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="versions")
    number = models.PositiveIntegerField(default=1)  # v1, v2 … in the file name
    name = models.CharField(max_length=100, default="Version 1")
    is_current = models.BooleanField(default=True)
    # {"tables": [{"name", "table", "source_label", "input_source", "rows"}],
    #  "waiting": [recipe tables with no data yet], "recipe": {"steps": [...], …},
    #  "rules": [...], "rule_notes": {...}} — never a password or an API key.
    state = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    saved_at = models.DateTimeField(null=True, blank=True)
    # "Undo last update": the state before it (its tables are in v1.undo.duckdb), or None.
    undo_state = models.JSONField(null=True, blank=True)
    # The last update's summary, e.g. "Bank statement: 1,200 → 1,260 rows · Flags: 14 → 9".
    last_update = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ["workspace", "number"]
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "number"], name="findata_unique_workspace_version"
            )
        ]

    def __str__(self):
        return f"{self.workspace.name} · {self.name}"


class Dashboard(models.Model):
    """A dashboard of a workspace (Phase 26): HTML plus named SQL queries, e.g.
    <script type="text/findata-sql" name="sales_by_month">SELECT …</script>. Each time it is
    opened, the queries run on the workspace's current version and their rows go into the page
    as window.FINDATA; the HTML never reads the data itself (see findata.dashboards)."""

    SOURCE_CHOICES = [("upload", "Uploaded"), ("ai", "Made with AI")]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="dashboards")
    name = models.CharField(max_length=100)
    html = models.TextField()
    queries = models.JSONField(default=list, blank=True)  # [{"name", "sql"}] from the HTML
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default="upload")
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    changed_by = models.CharField(max_length=150, blank=True)
    changed_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["workspace", "name"]
        constraints = [
            models.UniqueConstraint(
                models.functions.Lower("name"), "workspace", name="findata_unique_dashboard"
            )
        ]

    def __str__(self):
        return f"{self.workspace.name} · {self.name}"


class DueTask(models.Model):
    """One host task for one expected As-of date of a periodic report (Phase 33).
    Example: Trial balance, as of 31-12-2026, due 31-12-2026, the host's task "57", open."""

    OPEN, DONE, CANCELLED, BY_HAND = "open", "done", "cancelled", "by_hand"
    STATE_CHOICES = [
        (OPEN, "Open"),
        (DONE, "Done by FinData"),  # the upload closed it: an undo opens it again
        (CANCELLED, "Cancelled"),
        (BY_HAND, "Closed by a person"),  # finished in the host: FinData leaves it alone
    ]

    company_key = models.CharField(max_length=40, db_index=True)
    dataset = models.ForeignKey(Dataset, on_delete=models.CASCADE, related_name="due_tasks")
    as_of = models.DateField()
    due_date = models.DateField()
    owner = models.CharField(max_length=150, blank=True, default="")  # the host's person id
    task_ref = models.CharField(max_length=100)  # the host's task id
    state = models.CharField(max_length=10, choices=STATE_CHOICES, default=OPEN)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["dataset", "as_of"]
        constraints = [
            models.UniqueConstraint(fields=["dataset", "as_of"], name="findata_one_task_per_date")
        ]

    def __str__(self):
        return f"{self.dataset.name} · {self.as_of:%d-%m-%Y} ({self.state})"


class AllotRule(models.Model):
    """A saved filter that allots a periodic report's rows to a person (Phase 34), e.g.
    Area is one of Pune, Nashik -> Ravi. Rules run top to bottom; the first match wins."""

    dataset = models.ForeignKey(Dataset, on_delete=models.CASCADE, related_name="allot_rules")
    position = models.PositiveIntegerField(default=0)
    # The follow-up table's own filter (Phase 36), as its URL query: column filters, the
    # Advanced filter and the Find box, e.g. "area=pune&af=amount:gt:5000". What you see is
    # what the rule takes.
    table_filter = models.TextField(blank=True, default="")
    # Phase 34's filter shape, kept only for an old rule that couldn't be turned into a
    # table filter: [{"column": "Area", "op": "in", "values": ["Pune"]}, ...]
    filters = models.JSONField(default=list, blank=True)
    person_id = models.CharField(max_length=150)
    person_name = models.CharField(max_length=150)
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "id"]

    def __str__(self):
        return f"{self.dataset.name} → {self.person_name}"


class FollowUpLog(models.Model):
    """One change to one follow-up value (or to "Allotted to"), e.g.
    Receivables, 13-12-2026, INV-102, Expected date: 15-12-2026 -> 20-12-2026, by ravi."""

    dataset = models.ForeignKey(Dataset, on_delete=models.CASCADE, related_name="follow_up_log")
    as_of = models.DateField()
    row_key = models.CharField(max_length=500)  # browse.key_text of the row
    column = models.CharField(max_length=100)  # the label people saw
    old = models.TextField(blank=True)
    new = models.TextField(blank=True)
    by = models.CharField(max_length=150, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-at", "-id"]
        indexes = [models.Index(fields=["dataset", "row_key"], name="findata_fu_log_row")]

    def __str__(self):
        return f"{self.dataset.name} · {self.row_key} · {self.column}"


# ---------- row actions (Phase 38, findata/actions.py) ----------


class RowPick(models.Model):
    """Rows a person ticked and sent to a host app's action, e.g. 2 sales rows → "Create task".
    The host page reads them with findata.actions.read_pick(request, token). Only the person
    who made it may read it, for a day."""

    BROWSE, FOLLOW_UPS, FINDINGS = "browse", "follow_ups", "findings"
    WS_TABLE, WS_FINDINGS = "ws_table", "ws_findings"  # a workspace's table / Errors & flags
    SCREEN_CHOICES = [
        (BROWSE, "Browse"),
        (FOLLOW_UPS, "Follow-ups"),
        (FINDINGS, "Findings"),
        (WS_TABLE, "Workspace table"),
        (WS_FINDINGS, "Workspace errors & flags"),
    ]

    token = models.CharField(max_length=40, unique=True)  # the ?pick= code in the host's address
    company_key = models.CharField(max_length=40, db_index=True)
    # A pick comes from a dataset, or (Phase 41) from a workspace's current version: then it is
    # only a copy (workspace rows have no lasting key, so they get no badges).
    dataset = models.ForeignKey(
        Dataset, on_delete=models.CASCADE, related_name="row_picks", null=True, blank=True
    )
    workspace = models.ForeignKey(
        "Workspace", on_delete=models.CASCADE, related_name="row_picks", null=True, blank=True
    )
    version_name = models.CharField(max_length=100, blank=True)  # the workspace's, e.g. "March"
    table = models.CharField(max_length=200, blank=True)  # the workspace's table, e.g. "Result"
    action = models.CharField(max_length=40)  # the host's key, e.g. "task"
    action_label = models.CharField(max_length=100)  # "Create task"
    screen = models.CharField(max_length=12, choices=SCREEN_CHOICES)
    user_id = models.CharField(max_length=40)  # who ticked (the host's user id, as text)
    user_name = models.CharField(max_length=150, blank=True)
    columns = models.JSONField(default=list)  # [[name, label], ...] in the table's order
    # [{"key": {...}, "label": "S1 | 2", "values": {...}, "finding": None or {...}}, ...]
    rows = models.JSONField(default=list, encoder=DjangoJSONEncoder)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        source = self.dataset.name if self.dataset_id else f"{self.workspace} · {self.table}"
        return f"{self.action_label}: {len(self.rows)} rows of {source}"


class RowActionMark(models.Model):
    """A row's badge after a host app acted on it, e.g. 📌 Task #45 on INV-101.
    `row_label` is the row's key as text, the way rule findings write it ("2026-04-01 | S1")."""

    company_key = models.CharField(max_length=40, db_index=True)
    dataset = models.ForeignKey(Dataset, on_delete=models.CASCADE, related_name="row_marks")
    row_label = models.CharField(max_length=200)  # actions.LABEL_KEEP: long keys are cut
    action = models.CharField(max_length=40)
    action_label = models.CharField(max_length=100)
    ref = models.CharField(max_length=100)  # what the host made, e.g. "Task #45"
    link = models.CharField(max_length=500, blank=True)
    pick = models.ForeignKey(
        RowPick, on_delete=models.SET_NULL, null=True, blank=True, related_name="marks"
    )
    created_by = models.CharField(max_length=150, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [models.Index(fields=["dataset", "row_label"], name="findata_mark_row")]
        constraints = [
            models.UniqueConstraint(
                fields=["dataset", "row_label", "action", "ref"], name="findata_unique_mark"
            )
        ]

    def __str__(self):
        return f"{self.ref} on {self.dataset.name} · {self.row_label}"
