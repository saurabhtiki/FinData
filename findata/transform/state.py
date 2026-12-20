"""One user's work, in memory only: the uploaded tables, the step list and its result.

    store = registry.for_request(request, create=True)[0]
    store.add_upload(...)          # findata.core loads the file, the rows become a pandas table
    store.add_step(step)           # checked, run, kept only if it works
    store.result                   # every table after all steps: what the user downloads

Uploaded tables are kept as they came in; the result is always worked out again from them,
so "undo the last step" is exact.
"""

import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import urlencode

import pandas as pd
from django.utils.module_loading import import_string

from findata.core.api_fetch import ApiLimits, ApiRequest, fetch_json, safe_url
from findata.core.databases import (
    Limits,
    Server,
    Table,
    check_select,
    check_server,
    list_tables,
    open_sqlite,
    reading,
)
from findata.core.fixes import FixRejected, bad_values, convert_column
from findata.core.frames import dataset_frame
from findata.core.loading import (
    EXCEL_TYPES,
    JSON_TYPES,
    SheetPreview,
    UploadRejected,
    load_file,
    load_rows,
    preview_file,
)
from findata.core.store import MB, Dataset, DataStore, StoreRegistry

from . import company_data, conf
from .ai import prompt
from .ai.proposal import (
    UNREADABLE,
    ChatTurn,
    Proposal,
    ProposedStep,
    check_steps,
    parse_reply,
    read_proposal,
    recheck_settings,
)
from .ai.providers import AiFailed, AiSettings, chat, list_models
from .engine.cleaner.naming import MAX_SHEET_NAME_LENGTH
from .engine.exceptions import TransformError
from .engine.params import ParamKind
from .engine.pipeline import (
    StepOutcome,
    TransformStep,
    append_step,
    apply_steps_with_report,
    input_names,
    remove_last_step,
    replace_last_step,
    validate_step,
)
from .engine.registry import get_operation
from .engine.template import PipelineTable
from .engine.workspace import (
    NamedFrame,
    columns_of,
    name_key,
    normalise_frame_name,
    suggest_frame_name,
)
from .inputs import api_source, database_source, file_source, keep_odd_columns, part_of

logger = logging.getLogger(__name__)

SESSION_KEY = "transform_data_store"
PENDING_MINUTES = 10  # how long a database connection (or a checked file) waits for "Load"
PREVIEW_TOP = 10  # rows shown from the top of a file before loading …
PREVIEW_BOTTOM = 5  # … and from the bottom (e.g. a Total row)
AI_GONE_MESSAGE = (
    "This suggestion was replaced or accepted (perhaps in another tab). Ask the AI again."
)
GONE_MESSAGE = (
    f"These files are no longer waiting (after {PENDING_MINUTES} minutes, or other files "
    "were picked since). Pick the files again."
)


def _expired(made_at: float) -> bool:
    return time.monotonic() - made_at > PENDING_MINUTES * 60


@dataclass
class PendingSource:
    """A database the user connected to but hasn't loaded tables from yet. In memory only:
    it holds the password (or the SQLite file), so it never goes into the session."""

    label: str  # "erp on 192.168.1.20" or "shop.sqlite"
    tables: list[Table]
    server: Server | None = None
    sqlite_bytes: bytes | None = field(default=None, repr=False)
    made_at: float = field(default_factory=time.monotonic)
    # Sent with the tick list, so "Load" can't read from a database connected since.
    source_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def expired(self) -> bool:
        return _expired(self.made_at)


@dataclass
class PendingFile:
    """A picked file waiting for "Load", with its first and last rows (none for JSON)."""

    name: str
    data: bytes = field(repr=False)
    previews: list[SheetPreview] = field(default_factory=list)

    @property
    def is_excel(self) -> bool:
        return os.path.splitext(self.name)[1].lower() in EXCEL_TYPES


@dataclass
class PendingFiles:
    """Files the user picked and is checking (header row, rows to skip). In memory only."""

    files: list[PendingFile]
    made_at: float = field(default_factory=time.monotonic)
    upload_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def expired(self) -> bool:
        return _expired(self.made_at)


@dataclass
class StagedLoad:
    """Files loaded into DuckDB but not added yet: some columns are mostly numbers (or
    dates) with a few odd values, and the user decides about those first."""

    datasets: list[Dataset]
    sources: dict[int, dict] = field(default_factory=dict)  # dataset id → how it was read
    names: dict[int, str] = field(default_factory=dict)  # dataset id → the name typed for it
    made_at: float = field(default_factory=time.monotonic)
    staged_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def expired(self) -> bool:
        return _expired(self.made_at)


@dataclass
class ColumnFix:
    """One mixed column on the fix screen."""

    key: str  # form field name: "fix-<dataset number>-<column position>"
    dataset: Dataset
    column: str
    kind: str  # what it mostly is: "number", "date" or "boolean"
    bad_values: list[tuple[str, int]]  # each odd value, how many times

    @property
    def file_name(self) -> str:
        return self.dataset.source_file.replace(" › ", " - ")

    @property
    def kind_words(self) -> str:
        """ "numbers", "dates" or "yes / no values", for the fix screen."""
        return {"number": "numbers", "date": "dates", "boolean": "yes / no values"}[self.kind]


@dataclass
class AiCandidate:
    """AI settings that passed "Test connection", waiting for the user to pick a model."""

    settings: AiSettings
    models: list[str]
    made_at: float = field(default_factory=time.monotonic)
    # Sent with the model list, so "Save" can't pick up a test made since in another tab.
    candidate_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def expired(self) -> bool:
        return _expired(self.made_at)


@dataclass
class HostLink:
    """Set when a host app (e.g. FinData) opened this page with its tables and recipe.
    The page then shows "Use this table in <name>" and hides adding / removing tables.
    A host that opens it with no tables (`add_data`) lets the user add files, databases and
    APIs here; with `several` the user ticks one or more tables to send back."""

    name: str  # "FinData"
    context: dict  # handed back to the host's RETURN_HOOK as it was given
    cancel_url: str
    recipe_name: str = ""
    output: str = ""  # the table picked last time, pre-selected
    several: bool = False  # send back the ticked tables ({name: table}), not one table
    outputs: list[str] = field(default_factory=list)  # pre-ticked when `several`
    return_hook: str = ""  # dotted path; "" = TRANSFORM_DATA["RETURN_HOOK"]
    add_data: bool = False  # opened with no tables: the user adds their own here


class StepRefused(Exception):
    """The step can't be added. The message is shown to the user as it is. `index` = the
    position of the step that failed on the data, when one did."""

    def __init__(self, message: str, index: int | None = None):
        super().__init__(message)
        self.index = index


class TransformStore(DataStore):
    def __init__(self, memory_mb: int | None = None):
        super().__init__(memory_mb)
        self.uploads: dict[str, NamedFrame] = {}  # name → table, in upload order
        self.steps: list[TransformStep] = []
        self.result: dict[str, NamedFrame] = {}  # every table after all steps
        self.outcomes: list[StepOutcome] = []
        self._pending: PendingSource | None = None
        self._pending_files: PendingFiles | None = None
        self._staged: StagedLoad | None = None
        # The tables a loaded recipe expects, to show what is still missing.
        self.recipe_tables: list[PipelineTable] = []
        self.host: HostLink | None = None
        # Errors & flags on the result tables (findata.transform.rules), kept with the recipe.
        self.rules: list[dict] = []
        # Ask AI on a rule page: the last questions per dataset or table ({"dataset:3": [...]},
        # newest first) and Notes for AI of Transform tables (a dataset's are saved with it).
        self.rule_questions: dict[str, list[str]] = {}
        self.rule_notes: dict[str, str] = {}
        # Column descriptions ({table: {column: text}}), kept with the recipe (data_notes.py).
        self.column_notes: dict[str, dict[str, str]] = {}
        # Relationships [{parent_table, parent_column, child_table, child_column}], likewise.
        self.relationships: list[dict[str, str]] = []
        # Transform with AI: provider, key and model. In memory only (never the session
        # database, never logged). One setup for the browser: its stores (one per company)
        # share the holder (TransformRegistry.for_request).
        self.ai_shared = SharedAi()
        self._ai_candidate: AiCandidate | None = None
        self.ai_proposal: Proposal | None = None  # suggested steps waiting for Accept
        self.ai_chat: list[ChatTurn] = []  # the last messages with the AI, oldest first
        self.ai_ask_options: dict = {}  # pins and samples of the last request (the form)

    # ---------- Transform with AI: settings ----------

    @property
    def ai_settings(self) -> AiSettings | None:
        return self.ai_shared.settings

    @ai_settings.setter
    def ai_settings(self, settings: AiSettings | None) -> None:
        self.ai_shared.settings = settings

    def test_ai(self, provider: str, base_url: str, api_key: str, timeout: float) -> AiCandidate:
        """Check the provider and key by listing its models; keep them until a model is
        picked. A blank key re-uses the saved one when provider and address are unchanged.
        Raises AiFailed with a plain message."""
        saved = self.ai_settings
        base_url = base_url.strip() if provider == "openai" else ""
        api_key = api_key.strip()
        if not api_key and saved and (saved.provider, saved.base_url) == (provider, base_url):
            api_key = saved.api_key
        settings = AiSettings(provider=provider, base_url=base_url, api_key=api_key)
        candidate = AiCandidate(settings=settings, models=list_models(settings, timeout))
        with self.lock:
            self._ai_candidate = candidate
        return candidate

    @property
    def ai_candidate(self) -> AiCandidate | None:
        with self.lock:
            if self._ai_candidate is not None and self._ai_candidate.expired:
                self._ai_candidate = None
            return self._ai_candidate

    def choose_ai_model(
        self, model: str, allowed: tuple[str, ...], candidate_id: str, dashboard_model: str = ""
    ) -> AiSettings:
        """Save the tested settings with the picked model (if its provider is still allowed).
        dashboard_model: the model that makes dashboards (Phase 29); "" = the same model."""
        with self.lock:
            candidate = self.ai_candidate
            if candidate is not None and candidate.candidate_id != candidate_id:
                logger.info("AI model not saved: another connection test was made since")
                raise AiFailed(
                    "You tested another connection since (perhaps in another tab). "
                    "Test the connection again."
                )
            if candidate is None:
                raise AiFailed(
                    f"The connection test is too old (over {PENDING_MINUTES} minutes). "
                    "Test the connection again."
                )
            if candidate.settings.provider not in allowed:
                raise AiFailed("This provider is switched off here. Pick another one.")
            if model not in candidate.models:
                raise AiFailed("Pick a model from the list.")
            if dashboard_model and dashboard_model not in candidate.models:
                raise AiFailed("Pick the model for dashboards from the list.")
            candidate.settings.model = model
            candidate.settings.dashboard_model = "" if dashboard_model == model else dashboard_model
            self.ai_settings, self._ai_candidate = candidate.settings, None
            return self.ai_settings

    def forget_ai(self) -> None:
        with self.lock:
            self.ai_settings = self._ai_candidate = None

    # ---------- Transform with AI: suggested steps ----------

    def ask_ai(
        self,
        request: str,
        pins: list[tuple[str, str]],
        sample_rows: int,
        timeout: float,
        keep_messages: int = 10,
    ) -> Proposal:
        """Send the request (with the chat so far, the tables, steps, the current suggestion
        and pinned columns) and keep the suggested steps, checked on a copy of the tables.
        An answer that can't be used is sent back once to be fixed. Nothing changes until
        accept_ai. A question leaves the current suggestion as it is. Raises AiFailed."""
        with self.lock:  # `result` is replaced, never changed, so it can be read outside the lock
            settings, tables, steps = self.ai_settings, self.result, list(self.steps)
            history = [{"role": turn.role, "content": turn.content} for turn in self.ai_chat]
            current = self.ai_proposal
            suggestion = [item.step for item in current.steps if item.step] if current else []
        if settings is None:
            raise AiFailed("Set up the AI first: pick a provider, test the key, pick a model.")
        message = prompt.user_message(request, tables, steps, pins, sample_rows, suggestion)
        messages = [*history, {"role": "user", "content": message}]
        system = prompt.system_prompt()
        answer = chat(settings, system, messages, timeout)
        try:
            reply = parse_reply(answer)
            proposal = read_proposal(reply, request, tables)
            problems = proposal.problems
        except AiFailed as error:
            problems = ["Not valid JSON." if str(error) == UNREADABLE else str(error)]
        if problems:  # one more try, told what was wrong
            logger.info("AI answer can't be used (%s problems); asking once more", len(problems))
            messages += [
                {"role": "assistant", "content": answer},
                {"role": "user", "content": prompt.fix_message(problems)},
            ]
            reply = parse_reply(chat(settings, system, messages, timeout))
            proposal = read_proposal(reply, request, tables)
            proposal.retried = True
        proposal.checked_on = tables
        steps_count = len(proposal.steps)
        shown = (
            proposal.question
            or proposal.explain
            or (f"Suggested {steps_count} step{'s' if steps_count != 1 else ''}.")
        )
        with self.lock:
            if not proposal.question:
                if tables is not self.result:  # changed meanwhile (another tab): check again later
                    proposal.before, proposal.checked_on = [], None
                self.ai_proposal = proposal
                self.refresh_memory()
            self.ai_chat += [
                ChatTurn("user", request, request),
                ChatTurn(
                    "assistant", json.dumps(reply, ensure_ascii=False), shown, proposal.choices
                ),
            ]
            del self.ai_chat[: max(0, len(self.ai_chat) - keep_messages)]
            while self.ai_chat and self.ai_chat[0].role != "user":
                del self.ai_chat[0]  # the AI needs the chat to start with the user
        return proposal

    def new_ai_chat(self) -> None:
        """Forget the chat and the suggestion (the AI settings stay)."""
        with self.lock:
            self.ai_chat, self.ai_proposal, self.ai_ask_options = [], None, {}

    @property
    def ai_turns(self) -> list[ChatTurn]:
        with self.lock:
            return list(self.ai_chat)

    def ai_tables(self, proposal_id: str) -> tuple[Proposal, list[dict[str, NamedFrame]]]:
        """The suggestion, checked on today's tables, and the tables before each step."""
        with self.lock:
            proposal = self._proposal(proposal_id)
            return proposal, self._ai_check(proposal)

    def _ai_check(self, proposal: Proposal, changed: bool = False) -> list[dict[str, NamedFrame]]:
        """Dry-run the suggested steps again only when they or the tables changed (a dry run
        works on the full data)."""
        if changed or proposal.checked_on is not self.result:
            proposal.before = check_steps(proposal.steps, self.result)
            proposal.checked_on = self.result
        return proposal.before

    def remove_ai_step(self, proposal_id: str, index: int) -> Proposal:
        with self.lock:
            proposal = self._proposal(proposal_id)
            self._ai_index(proposal, index)
            del proposal.steps[index]
            self._ai_check(proposal, changed=True)
            return proposal

    def change_ai_setting(self, proposal_id: str, index: int, param: str, value: str) -> Proposal:
        """Set one setting (e.g. the column) of a suggested step."""
        with self.lock:
            proposal = self._proposal(proposal_id)
            item = self._ai_index(proposal, index)
            if item.step is None:
                raise AiFailed("This step can't be changed. Remove it.")
            spec = get_operation(item.step["operation"])
            found = [p for p in spec.params if p.name == param and p.kind is ParamKind.COLUMN]
            if not found:
                logger.info("AI step change refused: %r is not a column setting", param)
                raise AiFailed("That setting can't be changed here. Use Edit.")
            tables = self._ai_check(proposal)[index]
            table = str(item.step.get("inputs", {}).get(found[0].from_role) or "")
            if value and value not in [str(column) for column in columns_of(tables, table)]:
                logger.info("AI step change refused: no column %r in %r", value, table)
                raise AiFailed(f"Table “{table}” has no column “{value}”. Pick one from the list.")
            item.step["params"][param] = value
            recheck_settings(item)
            self._ai_check(proposal, changed=True)
            return proposal

    def replace_ai_step(self, proposal_id: str, index: int, step) -> Proposal:
        """Put the edited step (from the step form) in place of a suggested one."""
        with self.lock:
            proposal = self._proposal(proposal_id)
            explain = self._ai_index(proposal, index).explain
            proposal.steps[index] = ProposedStep(step=step, explain=explain)
            self._ai_check(proposal, changed=True)
            return proposal

    def accept_ai(self, proposal_id: str) -> list[StepOutcome]:
        """Add every suggested step, in order: all of them, or (on a problem) none.
        Raises AiFailed, or StepRefused naming the step."""
        with self.lock:
            proposal = self._proposal(proposal_id)
            self._ai_check(proposal)  # each step checked, in order, on the tables of now
            if not proposal.steps:
                raise AiFailed("No steps left to add. Ask the AI for something else.")
            if not proposal.ready:
                raise AiFailed("Fix or remove the steps marked in red first.")
            self._refuse_if_failed()
            first = len(self.steps)
            try:  # one run for all of them; nothing is kept unless every step runs
                outcomes = self._commit(self.steps + [item.step for item in proposal.steps])
            except StepRefused as error:
                if error.index is not None and error.index >= first:
                    number = error.index - first + 1
                    raise StepRefused(f"Suggested step {number}: {error}", error.index) from error
                raise
            self.ai_proposal = None
            return outcomes[first:]

    def discard_ai(self) -> Proposal | None:
        """Drop the suggestion; returns it (its request fills the box again)."""
        with self.lock:
            proposal, self.ai_proposal = self.ai_proposal, None
            return proposal

    def _proposal(self, proposal_id: str) -> Proposal:
        if self.ai_proposal is None or self.ai_proposal.proposal_id != proposal_id:
            logger.info("AI suggestion refused: replaced or gone")
            raise AiFailed(AI_GONE_MESSAGE)
        return self.ai_proposal

    @staticmethod
    def _ai_index(proposal: Proposal, index: int) -> ProposedStep:
        if not 0 <= index < len(proposal.steps):
            raise AiFailed("That step is no longer in the list.")
        return proposal.steps[index]

    # ---------- tables ----------

    def add_upload(self, file_name: str, data) -> list[str]:
        """Load a CSV / Excel / JSON file (one table per sheet or JSON list). Returns the new
        table names. Raises findata.core.loading.UploadRejected with a plain message."""
        with self.lock:
            return self._add_datasets(
                load_file(self, file_name, data),
                _file_label,
                source_of=lambda dataset: file_source(file_name, dataset),
            )

    def check_new_names(self, wanted, then: str = "Pick another name.") -> None:
        """Names typed for new tables: not blank, at most 31 characters (Excel's limit for a
        sheet, as the download is one), not taken (any capitals), not twice.
        Raises UploadRejected with a plain message ending with `then`."""
        taken = {name_key(name) for name in [*self.uploads, *self.result]}
        seen: set[str] = set()
        for raw in wanted:
            name = str(raw).strip()
            if not name:
                logger.info("Table name refused: blank")
                raise UploadRejected("Give each table a name, e.g. Sales.")
            if len(name) > MAX_SHEET_NAME_LENGTH:
                logger.info("Table name refused: %s is too long", name)
                raise UploadRejected(
                    f"“{name}” is too long: keep table names to {MAX_SHEET_NAME_LENGTH} "
                    "characters (Excel's limit for a sheet), e.g. Sales 2025."
                )
            key = name_key(name)
            if key in taken:
                logger.info("Table name refused: %s is taken", name)
                raise UploadRejected(f"A table called “{name}” is already loaded. {then}")
            if key in seen:
                logger.info("Table name refused: %s twice", name)
                raise UploadRejected(f"Two new tables can't both be called “{name}”. {then}")
            seen.add(key)

    def suggested_names(self, wanted: list[tuple[str, str]]) -> list[str]:
        """The names the boxes start with, one per new table: [(usual name, sheet or "")] →
        a missing table of the loaded recipe (the one from that sheet, else the next one),
        else the usual name made free (sales, sales_2 …)."""
        loaded = {name_key(name) for name in self.uploads}
        missing = [t for t in self.recipe_tables if name_key(t.name) not in loaded]
        taken, names = [*self.uploads, *self.result], []
        for usual, sheet in wanted:
            match = next(
                (
                    t
                    for t in missing
                    if sheet and (t.sheet_name or "").casefold() == sheet.casefold()
                ),
                missing[0] if missing else None,
            )
            if match is not None:
                missing.remove(match)
                name = match.name
            else:
                name = suggest_frame_name(usual, [*taken, *names])
            names.append(name)
        return names

    # ---------- files: check rows, load, fix odd values ----------

    def preview_upload(self, files: list[tuple[str, bytes]]) -> tuple[PendingFiles, list[str]]:
        """The first and last rows of each CSV / Excel file, to pick the header row and the
        rows to skip. Keeps the files until "Load". Returns them, plus an error for each file
        that can't be read (e.g. "a.txt: Only CSV, XLSX … can be uploaded.")."""
        self.forget_staged()
        kept, errors = [], []
        for name, data in files:
            suffix = os.path.splitext(name)[1].lower()
            try:
                previews = (
                    []  # JSON: no rows to pick; load_file checks it
                    if suffix in JSON_TYPES
                    else preview_file(self, name, data, top=PREVIEW_TOP, bottom=PREVIEW_BOTTOM)
                )  # (preview_file also refuses other file types with a plain message)
            except UploadRejected as error:  # findata.core logged it
                errors.append(f"{name}: {error}")
                continue
            kept.append(PendingFile(name=name, data=data, previews=previews))
        pending = PendingFiles(files=kept)
        self._set_pending_files(pending if kept else None)
        return pending, errors

    @property
    def pending_files(self) -> PendingFiles | None:
        if self._pending_files is not None and self._pending_files.expired:
            self._set_pending_files(None)
        return self._pending_files

    def _set_pending_files(self, pending: PendingFiles | None) -> None:
        with self.lock:
            self._pending_files = pending
            self.refresh_memory()  # the waiting files count towards memory

    def load_pending_files(
        self,
        upload_id: str,
        rows: dict[tuple[int, int], tuple[int | None, int]],
        names: dict[tuple[int, int], str] | None = None,
    ) -> list[tuple[str, list[str]]] | None:
        """Load the checked files. rows[(file number, sheet number)] = (header row, rows to
        skip at the bottom), as picked on the preview; names[(file number, sheet number)] =
        the table name typed for it (a JSON file: (number, 0), the start of its tables' names).
        All or nothing.
        Returns [(file name, its table names)], or None when some columns need a fix first
        (see `fixes()`, then `finish_staged`). Raises UploadRejected."""
        with self.lock:  # checked inside the lock, so a double click can't load twice
            pending = self.pending_files
            if pending is None or pending.upload_id != upload_id:
                logger.info("File load refused: the checked files are gone or replaced")
                raise UploadRejected(GONE_MESSAGE)
            names = names or {}
            self.check_new_names(names.values())  # before reading: the files stay on a mistake
            self.forget_staged()
            loaded: list[Dataset] = []
            sources: dict[int, dict] = {}
            typed: dict[int, str] = {}
            try:
                for number, file in enumerate(pending.files):
                    header_row, skip_bottom = _row_options(file, number, rows)
                    try:
                        datasets = load_file(
                            self,
                            file.name,
                            file.data,
                            header_row=header_row,
                            skip_bottom=skip_bottom,
                        )
                    except UploadRejected as error:
                        raise UploadRejected(f"{file.name}: {error}") from error
                    loaded += datasets
                    for dataset in datasets:
                        part = part_of(dataset)
                        wanted = _typed_name(file, number, dataset, len(datasets), names)
                        if wanted:
                            typed[dataset.dataset_id] = wanted
                        sources[dataset.dataset_id] = file_source(
                            file.name,
                            dataset,
                            _for_part(header_row, part),
                            _for_part(skip_bottom, part) or 0,
                        )
                staged = StagedLoad(datasets=loaded, sources=sources, names=typed)
                needs_fixes = bool(self._fixes_of(staged))
            except BaseException:
                self._drop_datasets(loaded)  # the files stay, so the user can pick again
                raise
            if needs_fixes:
                self._set_pending_files(None)
                self._staged = staged
                self.refresh_memory()
                return None
            try:
                added = self._add_staged(staged)
            except UploadRejected:  # a name (checked before anything was dropped)
                self._drop_datasets(loaded)  # the files stay: pick another name, Load again
                raise
            self._set_pending_files(None)
            return added

    @property
    def staged(self) -> StagedLoad | None:
        if self._staged is not None and self._staged.expired:
            self.forget_staged()
        return self._staged

    def fixes(self) -> list[ColumnFix]:
        """The mixed columns of the staged files, with their odd values."""
        staged = self.staged
        return self._fixes_of(staged) if staged else []

    def _fixes_of(self, staged: StagedLoad) -> list[ColumnFix]:
        found = []
        for dataset_number, dataset in enumerate(staged.datasets):
            for position, column in enumerate(dataset.columns):
                if column.mixed and column.mixed_kind:
                    found.append(
                        ColumnFix(
                            key=f"fix-{dataset_number}-{position}",
                            dataset=dataset,
                            column=column.name,
                            kind=column.mixed_kind,
                            bad_values=bad_values(self, dataset, column.name, limit=8),
                        )
                    )
        return found

    def finish_staged(self, staged_id: str, choices: dict[str, str]) -> list[tuple[str, list[str]]]:
        """Fix the odd values as chosen (choices[fix.key] = "blank", "zero" or "keep"), then
        add the tables. Raises UploadRejected, or FixRejected: then the staged files are kept
        so the user can choose again (columns already fixed stay fixed)."""
        with self.lock:  # checked inside the lock, so a double click can't add twice
            staged = self.staged
            if staged is None or staged.staged_id != staged_id:
                logger.info("Fix refused: the staged files are gone or replaced")
                raise UploadRejected(GONE_MESSAGE)
            # A table with a typed name may have been added since (e.g. in another tab)
            self.check_new_names(
                staged.names.values(), then="Upload the files again and pick another name."
            )
            for fix in self._fixes_of(staged):
                choice = choices.get(fix.key, "blank")
                source = staged.sources.get(fix.dataset.dataset_id)
                if source is not None:  # remembered for the recipe: next month, the same choice
                    kept = choice if choice in ("zero", "keep") else "blank"
                    source["odd_values"][fix.column] = kept
                if choice == "keep":
                    continue
                try:
                    convert_column(self, fix.dataset, fix.column, bad_values=choice)
                except FixRejected as error:  # findata.core logged it
                    raise FixRejected(f"{fix.column}: {error}") from error
            added = self._add_staged(staged)
            self._staged = None
            return added

    def forget_staged(self) -> None:
        with self.lock:
            staged, self._staged = self._staged, None
            if staged is not None:
                self._drop_datasets(staged.datasets)

    def _add_staged(self, staged: StagedLoad) -> list[tuple[str, list[str]]]:
        """Add every staged table: [(file name, its table names)], in file order."""
        try:
            names = self._add_datasets(
                staged.datasets,
                _file_label,
                run=False,
                source_of=lambda dataset: staged.sources.get(dataset.dataset_id),
                name_of=lambda dataset: staged.names.get(dataset.dataset_id, ""),
            )
        finally:
            self._run()
        by_file: dict[str, list[str]] = {}
        for dataset, name in zip(staged.datasets, names, strict=True):
            by_file.setdefault(dataset.source_file.split(" › ", 1)[0], []).append(name)
        return list(by_file.items())

    def _drop_datasets(self, datasets: list[Dataset]) -> None:
        for dataset in datasets:
            if dataset.dataset_id in self.datasets:
                self.remove_dataset(dataset.dataset_id)

    def add_api(
        self, request: ApiRequest, rows_at: str, limits: ApiLimits, name: str = ""
    ) -> list[str]:
        """Fetch JSON from a web API (one table per JSON list). `name`: the table's name (with
        several lists, the start of each one's name). Raises UploadRejected."""
        self.check_new_names([name] if name else [])
        address = safe_url(request.url)  # no ?query part: it may hold a key
        file_name = f"{address.rsplit('/', 1)[-1] or 'api'}.json"  # …/users → users.json

        def label_of(dataset) -> str:
            part = dataset.source_file.split(" › ", 1)
            return f"api: {address}" + (f" - {part[1]}" if len(part) > 1 else "")

        reply = fetch_json(request, limits)
        with self.lock:
            datasets = load_file(self, file_name, reply, rows_at=rows_at)
            return self._add_datasets(
                datasets,
                label_of,
                source_of=lambda dataset: api_source(request, rows_at, dataset),
                name_of=lambda dataset: _named(name, dataset, len(datasets)),
            )

    def add_company(
        self, frames: list[tuple[str, dict, pd.DataFrame]], typed: set[int] = frozenset()
    ) -> list[str]:
        """Add tables read from the host's own datasets (company_data.py): a list of
        (table name wanted, its recipe source, its rows). A taken name gets _2, like the others,
        except a name the user typed (`typed`: those frames' positions): that one must be free.
        Raises UploadRejected (nothing kept) when a typed name is taken, or they don't fit in
        this user's memory."""
        names = []
        with self.lock:
            typed_names = [frames[index][0] for index in sorted(typed)]
            self.check_new_names(typed_names)
            reserved = [normalise_frame_name(name) for name in typed_names]
            adding = sum(int(frame.memory_usage(deep=True).sum()) for _, _, frame in frames)
            needed = adding + self._frames_bytes(self.result)
            if needed > self.memory_limit_bytes:
                logger.warning(
                    "Company data refused: needs %s MB, limit %s MB",
                    needed // MB,
                    self.memory_limit_bytes // MB,
                )
                raise UploadRejected(
                    f"These tables need about {needed // MB:,} MB with the ones you have, more "
                    f"than the {self.memory_limit_bytes // MB:,} MB allowed per user. Tick fewer "
                    "datasets, or use ＋ Filter rows to bring only the rows you need."
                )
            for index, (wanted, source, frame) in enumerate(frames):
                if index in typed:
                    name = normalise_frame_name(wanted)
                else:
                    name = suggest_frame_name(wanted, [*self.uploads, *self.result, *reserved])
                self.uploads[name] = NamedFrame(
                    name=name,
                    frame=frame,
                    origin="upload",
                    source_label=company_data.label_of(source),
                    input_source=source,
                )
                names.append(name)
            self._run()
        return names

    # ---------- databases: connect, pick tables, load ----------

    def connect_server(
        self, server: Server, limits: Limits, block_internal: bool = True
    ) -> list[Table]:
        """List a live server's tables and keep the connection details until "Load"."""
        check_server(server, limits)
        check_db_host(server.host, block_internal, limits.allowed_hosts)
        tables = list_tables(server, limits)
        self._set_pending(PendingSource(label=server.label, tables=tables, server=server))
        return tables

    def connect_sqlite(self, file_name: str, data: bytes, limits: Limits) -> list[Table]:
        """List a SQLite file's tables and keep the file until "Load"."""
        with _sqlite_reader(data, limits) as reader:
            tables = reader.tables()
        self._set_pending(PendingSource(label=file_name, tables=tables, sqlite_bytes=data))
        return tables

    @property
    def pending(self) -> PendingSource | None:
        if self._pending is not None and self._pending.expired:
            self._set_pending(None)
        return self._pending

    def forget_pending(self) -> None:
        self._set_pending(None)

    def _set_pending(self, source: PendingSource | None) -> None:
        with self.lock:
            self._pending = source
            self.refresh_memory()  # a waiting SQLite file counts towards memory

    def load_from_database(
        self,
        source_id: str,
        picks: list[str],
        query: str,
        limits: Limits,
        block_internal: bool = True,
        names: dict[str, str] | None = None,
        query_name: str = "",
    ) -> list[str]:
        """Load the ticked tables and the optional query from the connected database.
        `names`: {database table: the name typed for it}; `query_name`: the query's.
        All or nothing: on an error the tables loaded so far are dropped and the connection
        is kept, so the user can fix the query and press Load again. Raises UploadRejected."""
        with self.lock:  # checked inside the lock, so a double click can't load twice
            return self._load_from_database(
                source_id, picks, query, limits, block_internal, names or {}, query_name
            )

    def _load_from_database(
        self,
        source_id: str,
        picks: list[str],
        query: str,
        limits: Limits,
        block_internal: bool,
        names_typed: dict[str, str],
        query_name: str,
    ) -> list[str]:
        source = self.pending
        if source is None:
            raise UploadRejected(
                f"The database connection was closed (after {PENDING_MINUTES} minutes or "
                "a restart). Connect again."
            )
        if source.source_id != source_id:
            logger.info("Database load refused: the list is from an older connection")
            raise UploadRejected(
                f"You connected to {source.label} since this list was shown. "
                "Connect again to pick tables from this database."
            )
        by_name = {table.name: table for table in source.tables}
        chosen = [by_name[name] for name in dict.fromkeys(picks) if name in by_name]
        query = query.strip()
        if query:
            query = check_select(query)
        if not chosen and not query:
            raise UploadRejected("Tick at least one table, or write a query.")
        # (table name, what the label shows, the SELECT that reads it, the table read, the
        # name typed for it)
        reads = [
            (
                table.name.rsplit(".", 1)[-1],
                table.name,
                table.select,
                table.name,
                names_typed.get(table.name, ""),
            )
            for table in chosen
        ]
        if query:
            reads.append(("query", "query", query, "", query_name))
        typed = [read[4] for read in reads if read[4]]
        self.check_new_names(typed)
        reserved = [normalise_frame_name(name) for name in typed]  # kept for their tables
        if source.server is not None:  # the name may point somewhere else since Connect
            check_db_host(source.server.host, block_internal, limits.allowed_hosts)
        names: list[str] = []
        with self._reader(source, limits) as reader:
            try:
                for name, shown, select, table_read, wanted in reads:
                    headers, rows = reader.rows(select)
                    label = f"sql: {source.label} - {shown}"
                    dataset = load_rows(self, name, label, headers, rows)
                    read_how = database_source(source.server, source.label, select, table_read)
                    names += self._add_datasets(
                        [dataset],
                        lambda _d, lb=label: lb,
                        run=False,
                        source_of=lambda _d, how=read_how: how,
                        name_of=lambda _d, wanted=wanted: wanted,
                        reserved=reserved,
                    )
            except Exception:
                for name in names:
                    self.uploads.pop(name, None)
                raise
            finally:
                self._run()
        self.forget_pending()
        return names

    @staticmethod
    def _reader(source: PendingSource, limits: Limits):
        if source.server is not None:
            return reading(source.server, limits)
        return _sqlite_reader(source.sqlite_bytes or b"", limits)

    def _add_datasets(
        self, datasets, label_of, run: bool = True, source_of=None, name_of=None, reserved=()
    ) -> list[str]:
        """Turn findata.core datasets into pandas tables. Call while holding `lock`.
        `source_of(dataset)`: how it was read (see `inputs`), kept for the recipe.
        `name_of(dataset)`: the name the user typed for it ("" = the usual name, made free
        with _2). A typed name must be free: else UploadRejected before anything is read or
        dropped, and nothing is added. `reserved`: names typed for tables still to come."""
        names = []
        typed = {d.dataset_id: (name_of(d) if name_of else "") for d in datasets}
        self.check_new_names([name for name in typed.values() if name])
        reserved = [*reserved, *(normalise_frame_name(name) for name in typed.values() if name)]
        try:
            # Read every table before removing any: removing a JSON list also removes its
            # child tables (e.g. orders → orders – items).
            frames = [(dataset, dataset_frame(self, dataset)) for dataset in datasets]
        finally:
            # The rows now live in pandas; DuckDB was only needed to read the data.
            self._drop_datasets(datasets)
        for dataset, frame in frames:
            wanted = typed[dataset.dataset_id]
            if wanted:
                name = normalise_frame_name(wanted.strip())
            else:
                name = suggest_frame_name(dataset.name, [*self.uploads, *self.result, *reserved])
            self.uploads[name] = NamedFrame(
                name=name,
                frame=frame,
                origin="upload",
                source_label=label_of(dataset),
                input_source=keep_odd_columns(source_of(dataset) if source_of else None, dataset),
            )
            names.append(name)
        if run:
            self._run()
        return names

    def start_for_host(
        self,
        tables: dict,
        steps: list[TransformStep],
        host: HostLink,
        recipe_tables: list[PipelineTable] | None = None,
        sources: dict[str, dict] | None = None,
    ) -> list[StepOutcome]:
        """Replace everything with the host's tables (label → pandas table) and steps.
        Steps that can't run are kept; `failed` says which one stopped. `recipe_tables`: the
        recipe's input tables, listed on the page until the user has added them all.
        `sources`: label → how the host read that table (kept in the recipe sent back)."""
        sources = sources or {}
        with self.lock:
            self.uploads = {
                label: NamedFrame(
                    name=label,
                    frame=frame,
                    origin="upload",
                    source_label=label,
                    input_source=sources.get(label),
                )
                for label, frame in tables.items()
            }
            self.steps, self.host = list(steps), host
            self.recipe_tables = list(recipe_tables or [])
            self._run()
            return self.outcomes

    def remove_upload(self, name: str) -> None:
        """Remove an uploaded table. Refused while a step reads it."""
        with self.lock:
            key = name_key(name)
            for number, step in enumerate(self.steps, start=1):
                if key in {name_key(used) for used in input_names(step)}:
                    logger.info("Remove refused: step %s uses %s", number, name)
                    raise StepRefused(
                        f"Step {number} uses “{name}”. Undo the steps that use it first."
                    )
            self.uploads = {held: t for held, t in self.uploads.items() if name_key(held) != key}
            self._run()

    def table(self, name: str) -> NamedFrame | None:
        key = name_key(name)
        return next((t for held, t in self.result.items() if name_key(held) == key), None)

    # ---------- steps ----------

    def add_step(self, step: TransformStep) -> StepOutcome:
        """Check and run a new last step. Kept only if it runs; else StepRefused."""
        with self.lock:
            self._refuse_if_failed()
            return self._try_steps(append_step(self.steps, step), base=self.result, step=step)

    def _refuse_if_failed(self) -> None:
        failed = self.failed
        if failed is not None:  # e.g. a recipe step that can't run on these tables
            message = (
                f"Step {failed.index + 1} can't run ({failed.message}). "
                "Undo the steps from there, or upload the missing table, then add new steps."
            )
            logger.info("Step refused, an earlier step fails: %s", failed.message)
            raise StepRefused(message)

    def replace_last(
        self, step: TransformStep, before_last: dict[str, NamedFrame] | None = None
    ) -> StepOutcome:
        """Swap the last step. `before_last` = tables_before_last(), if the caller has it."""
        with self.lock:
            if before_last is None:
                before_last = self._result_of(self.steps[:-1])
            return self._try_steps(replace_last_step(self.steps, step), base=before_last, step=step)

    def undo_last(self) -> None:
        with self.lock:
            self.steps = remove_last_step(self.steps)
            if not self.steps:
                self.recipe_tables = []  # no recipe step left that needs them
            self._run()

    def load_steps(self, steps: list[TransformStep]) -> list[StepOutcome]:
        """Use a recipe's steps on the tables loaded now. Steps that can't run are kept, and
        the outcomes say which one stopped and why."""
        with self.lock:
            self.steps = list(steps)
            self._run()
            return self.outcomes

    def clear_steps(self) -> None:
        with self.lock:
            self.steps = []
            self.recipe_tables = []
            self._run()

    def tables_before_last(self) -> dict[str, NamedFrame]:
        """The tables as they were before the last step (what "Edit last step" works on)."""
        with self.lock:
            return self._result_of(self.steps[:-1])

    @property
    def failed(self) -> StepOutcome | None:
        """The step that stopped the run, if one did (only after loading a recipe)."""
        return next((outcome for outcome in self.outcomes if not outcome.ok), None)

    # ---------- internals ----------

    def _result_of(self, steps: list[TransformStep]) -> dict[str, NamedFrame]:
        result, _ = apply_steps_with_report(self.uploads, steps)
        return result

    def _try_steps(
        self, steps: list[TransformStep], base: dict[str, NamedFrame], step: TransformStep
    ) -> StepOutcome:
        try:
            validate_step(step, base)
        except TransformError as error:
            logger.info("Step refused: %s", error)
            raise StepRefused(str(error)) from error
        return self._commit(steps)[-1]

    def _commit(self, steps: list[TransformStep]) -> list[StepOutcome]:
        """Run `steps` and keep them if every one runs and the tables fit in memory; else
        StepRefused (with the failed step's index) and nothing changes."""
        result, outcomes = apply_steps_with_report(self.uploads, steps)
        last = outcomes[-1] if outcomes else None
        if last is None or not last.ok or len(outcomes) < len(steps):
            message = last.message if last else "The step could not run."
            logger.info("Step failed on the data: %s", message)
            raise StepRefused(message, last.index if last else None)
        needed = self._frames_bytes(result)
        if needed > self.memory_limit_bytes:
            logger.warning(
                "Step refused: needs %s MB, limit %s MB",
                needed // MB,
                self.memory_limit_bytes // MB,
            )
            raise StepRefused(
                f"This step would need about {needed // MB:,} MB, more than the "
                f"{self.memory_limit_bytes // MB:,} MB allowed per user. Filter rows or remove "
                "columns first (a join on a repeated value can multiply rows)."
            )
        self.steps, self.result, self.outcomes = steps, result, outcomes
        self.refresh_memory()
        return outcomes

    def _run(self) -> None:
        self.result, self.outcomes = apply_steps_with_report(self.uploads, self.steps)
        self.refresh_memory()

    def refresh_memory(self) -> None:
        """DuckDB's memory plus the pandas tables (and a waiting SQLite file) held for this
        user."""
        super().refresh_memory()
        self.memory_used_bytes += self._frames_bytes(self.result)
        proposal = getattr(self, "ai_proposal", None)
        if proposal is not None and proposal.checked_on is not self.result:
            proposal.before, proposal.checked_on = [], None  # old tables: let them go
        if proposal is not None and proposal.before:  # the dry run's tables (each counted once)
            counted = {id(t.frame) for t in [*self.uploads.values(), *self.result.values()]}
            extra = {
                id(t.frame): t.frame
                for tables in proposal.before
                for t in tables.values()
                if id(t.frame) not in counted
            }
            self.memory_used_bytes += sum(
                int(frame.memory_usage(deep=True).sum()) for frame in extra.values()
            )
        pending = getattr(self, "_pending", None)
        if pending is not None and pending.sqlite_bytes:
            self.memory_used_bytes += len(pending.sqlite_bytes)
        files = getattr(self, "_pending_files", None)
        if files is not None:
            self.memory_used_bytes += sum(len(file.data) for file in files.files)

    def _frames_bytes(self, result: dict[str, NamedFrame]) -> int:
        """Memory of the uploaded tables plus `result`'s tables (each table counted once)."""
        frames = {id(t.frame): t.frame for t in [*self.uploads.values(), *result.values()]}
        return sum(int(frame.memory_usage(deep=True).sum()) for frame in frames.values())

    def close(self) -> None:
        with self.lock:
            self.uploads, self.result, self.steps, self.outcomes = {}, {}, [], []
            self._pending = self._pending_files = self._staged = None
            self.recipe_tables, self.host, self.rules = [], None, []
            self.rule_notes, self.workspace_waiting = {}, []  # "Start over" clears them too
            self.column_notes, self.relationships = {}, []
            self._ai_candidate = self.ai_proposal = None
            self.ai_shared = SharedAi()  # let go of the shared setup; the other stores keep it
            self.ai_chat, self.ai_ask_options = [], {}
        super().close()  # closes DuckDB, staged tables and all


def _file_label(dataset: Dataset) -> str:
    """ "sales.xlsx - Jan": the label the recipe code reads file and sheet from."""
    return dataset.source_file.replace(" › ", " - ")


def _for_part(option, part: str):
    """One sheet's header row / rows to skip, from load_file's option (a number or {sheet: n})."""
    return option.get(part) if isinstance(option, dict) else option


def _row_options(file: PendingFile, number: int, rows: dict):
    """load_file's header_row / skip_bottom for one file: plain numbers for a CSV, {sheet: n}
    for Excel; None / 0 for JSON, or where nothing was picked."""
    if not file.previews:
        return None, 0
    if not file.is_excel:
        return rows.get((number, 0), (None, 0))
    header_rows, skip_rows = {}, {}
    for sheet_number, preview in enumerate(file.previews):
        header_row, skip_bottom = rows.get((number, sheet_number), (None, 0))
        if header_row is not None:
            header_rows[preview.name] = header_row
        if skip_bottom:
            skip_rows[preview.name] = skip_bottom
    return header_rows or None, skip_rows or None


def _named(name: str, dataset, count: int) -> str:
    """A typed name for one of `count` tables read together: the name itself for one table;
    with several (JSON lists), the name plus the list's own part, e.g. "Orders – items"."""
    if not name.strip():
        return ""
    if count == 1:
        return name.strip()
    part = part_of(dataset)
    if not part:
        return name.strip()
    tail = f" – {part}"[: MAX_SHEET_NAME_LENGTH - 1]  # leave room for at least one letter
    return f"{name.strip()[: MAX_SHEET_NAME_LENGTH - len(tail)].rstrip()}{tail}"


def _typed_name(file: PendingFile, number: int, dataset, count: int, names: dict) -> str:
    """The name typed on the preview for this dataset of file `number` ("" = none)."""
    if not file.previews:  # JSON: one box per file
        return _named(names.get((number, 0), ""), dataset, count)
    if not file.is_excel:
        return names.get((number, 0), "").strip()
    part = part_of(dataset).casefold()
    for sheet_number, preview in enumerate(file.previews):
        if preview.name.casefold() == part:
            return names.get((number, sheet_number), "").strip()
    return ""


def check_db_host(host: str, block_internal: bool, allowed_hosts: tuple[str, ...]) -> None:
    """Refuse a database host inside the network (192.168.x, 10.x, localhost …) when
    block_internal is on, unless the host is in allowed_hosts. Raises UploadRejected."""
    if not block_internal or host.lower() in {name.lower() for name in allowed_hosts}:
        return
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except (socket.gaierror, UnicodeError) as error:
        logger.info("Database host not found: %s (%s)", host, error)
        raise UploadRejected(f"The server “{host}” was not found. Check the host name.") from error
    for address in addresses:
        if not ipaddress.ip_address(address.split("%")[0]).is_global:
            logger.warning("Database address refused: %s → %s", host, address)
            raise UploadRejected(
                f"“{host}” is an address inside the network or on this server, which is not "
                "allowed. Ask the administrator to add it to the allowed database hosts."
            )


@contextmanager
def _sqlite_reader(data: bytes, limits: Limits):
    """Open SQLite bytes read-only. SQLite needs a real file, so a temporary one is written
    and always deleted afterwards."""
    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as handle:
        handle.write(data)
    try:
        with open_sqlite(handle.name, limits) as reader:
            yield reader
    finally:
        try:
            os.unlink(handle.name)
        except OSError as error:  # e.g. still locked on Windows; the OS temp clean-up gets it
            logger.warning("Could not delete the temporary SQLite file: %s", error)


SPACE_KEY = "transform_data_space"  # the newest recipe run's space (host.py), for old links
RUN_SPACE = "run"
OWN_SPACE = "own"
SPACE_FIELD = "space"  # ?space=… in the address, or the X-Transform-Space header
SPACE_HEADER = "X-Transform-Space"
_SPACE_FORM = re.compile(r"^(own|run-[A-Za-z0-9_-]{6,40}|w\d{1,12}(v\d{1,6}|r)?)$")
_WORKSPACE_SPACE = re.compile(r"^w(\d+)(?:v(\d+)|(r))?$")
VIEW_MARK = "r"  # "w12r": the current version of workspace 12, opened to view only


def new_run_space() -> str:
    return f"{RUN_SPACE}-{secrets.token_urlsafe(9)}"


def space_of(request) -> str:
    """Which space this click works on. Each page sends its own (one per browser tab):
    "own" (the tab's own tables), "run-…" (a host's recipe run), "w12" (a saved workspace's
    current version), "w12r" (the same, opened to view only) or "w12v3" (its version 3).
    A request that sends none (an old link) gets the newest run, else "own"."""
    # Never the form body: reading it here would come before an upload view's own handler.
    headers = getattr(request, "headers", None) or {}  # a test client has no headers
    query = getattr(request, "GET", None) or {}
    sent = headers.get(SPACE_HEADER, "") or query.get(SPACE_FIELD, "")
    if sent and _SPACE_FORM.match(sent):
        return sent
    return request.session.get(SPACE_KEY) or OWN_SPACE


def home_url(request, table: str = "", anchor: str = "", space: str = "", tab: str = "") -> str:
    """The page's address in this request's space, e.g. /transform/?space=w12&table=Sales.
    `tab`: one of the page's tabs ("columns", "rules" …); "" = the first (Load & transform)."""
    from django.urls import reverse

    space = space or space_of(request)
    # "own" needs no mark unless a recipe run would catch a plain address (as before)
    marked = space != OWN_SPACE or bool(request.session.get(SPACE_KEY))
    query = {
        **({SPACE_FIELD: space} if marked else {}),
        **({"table": table} if table else {}),
        **({"tab": tab} if tab else {}),
    }
    url = reverse("transform_data:home")
    return f"{url}?{urlencode(query)}{anchor}" if query else f"{url}{anchor}"


def is_run_space(space: str) -> bool:
    return space.startswith(f"{RUN_SPACE}-")


def workspace_id_of(space: str) -> int | None:
    """12 for "w12" (its current version) and for "w12v3" (its version 3)."""
    found = _WORKSPACE_SPACE.match(space)
    return int(found.group(1)) if found else None


def is_view_space(space: str) -> bool:
    """True for "w12r": the workspace was opened with 👁 View (no edit lock is taken)."""
    found = _WORKSPACE_SPACE.match(space)
    return bool(found and found.group(3))


def store_space(space: str) -> str:
    """The store a space works on: "w12r" shares "w12"'s (the same tables, read once)."""
    return space[: -len(VIEW_MARK)] if is_view_space(space) else space


def version_number_of(space: str) -> int | None:
    """3 for "w12v3"; None for "w12" (the current version) and every other space."""
    found = _WORKSPACE_SPACE.match(space)
    return int(found.group(2)) if found and found.group(2) else None


def scope_of(request) -> str | None:
    """The host's scope for this request (TRANSFORM_DATA["SCOPE"], e.g. the company key).
    None: no hook, one store per browser as before. "": the hook is set but gives nothing."""
    path = conf.get("SCOPE")
    if not path:
        return None
    hook = import_string(path) if isinstance(path, str) else path
    return str(hook(request) or "")


def in_run_space(request) -> bool:
    return is_run_space(space_of(request))


def needs_scope(request) -> bool:
    """The host splits work by scope, but none is picked (e.g. no company yet)."""
    return not in_run_space(request) and scope_of(request) == ""


@dataclass
class SharedAi:
    """The AI setup, shared by one browser's stores (one per company and the run)."""

    settings: AiSettings | None = None


class TransformRegistry(StoreRegistry):
    """One store per scope (e.g. per company), plus one for a host's recipe run, so a run
    never wipes the tables of the user's own work. The AI setup is one per browser."""

    def session_key_for(self, request) -> str:
        space = space_of(request)
        if space != OWN_SPACE:  # a run or a workspace: its own store, whatever the company
            return f"{self.session_key}:{store_space(space)}"
        scope = scope_of(request)
        return f"{self.session_key}:{scope}" if scope else self.session_key

    def for_request(self, request, create: bool = False, keep_notice: bool = False):
        store, expired = super().for_request(request, create, keep_notice)
        if store is not None:
            shared = self.shared_ai(request)
            if shared is not None and store.ai_settings is None:
                store.ai_shared = shared
            current = store.ai_settings
            if current is None or current.saved:  # a key typed in this session wins (Phase 43)
                store.ai_settings = _saved_ai(request)
        return store, expired

    def shared_ai(self, request) -> SharedAi | None:
        """The AI setup made in any of this browser's stores (e.g. under another company)."""
        keys = list(request.session.keys())  # a session has no __iter__
        with self._lock:
            for key in keys:
                if key.split(":")[0] != self.session_key:
                    continue
                store = self._stores.get(request.session.get(key))
                if store is not None and store.ai_settings is not None:
                    return store.ai_shared
        return None

    def ai_settings_for(self, request) -> AiSettings | None:
        """The browser's AI setup, even when this company has no tables yet; else the person's
        saved one from the host (Phase 43)."""
        shared = self.shared_ai(request)
        if shared is not None and not shared.settings.saved:
            return shared.settings
        return _saved_ai(request)


def _saved_ai(request) -> AiSettings | None:
    from findata import company

    return company.saved_ai_settings(request)


registry = TransformRegistry(TransformStore, SESSION_KEY)
