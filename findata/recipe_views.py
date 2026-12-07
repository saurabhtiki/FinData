"""Recipe screens: set up the inputs → run (or build / edit in Transform Data) → normal upload.

Month 1:  Recipe inputs (add "Salary master" = file, "Attendance" = Tally server) → Run page →
          Build recipe → Transform Data opens with both tables → "Use this table in FinData"
          → take_output saves the recipe and the cleaned CSV → mapping → preview → confirm.
Month 2:  Run page → drop the file, type the password → Next → straight to the preview
          (mapping only if the columns changed). A failed step opens Transform Data.
"""

import logging

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from findata.core.store import ServerBusy
from findata.transform.host import HostRefused, open_for_host
from findata.transform.screens import TRANSFORM_CHOICES, odd_block

from . import api_source, db_source
from . import company as companies
from . import recipe as recipes
from . import upload as uploads
from .models import Dataset, DbConnection, Recipe, RecipeInput, Upload
from .upload_views import _as_of_context, _own_upload, _straight_to_preview, _user
from .views import _own_dataset, _page, company_required

logger = logging.getLogger(__name__)

HOST_NAME = "FinData"
BUILD, EDIT, RUN = "build", "edit", "run"


def _number(value) -> int | None:
    """A posted / query id, or None when it isn't a whole number (?edit=abc)."""
    return int(value) if str(value or "").isdigit() else None


def recipe_of(dataset: Dataset) -> Recipe | None:
    return Recipe.objects.filter(dataset=dataset).first()


def _own_recipe(request, pk: int) -> tuple[Dataset, Recipe | None]:
    dataset = _own_dataset(request, pk)
    return dataset, recipe_of(dataset)


# ---------- recipe inputs ----------


@require_http_methods(["GET", "POST"])
@company_required(upload=True)
def inputs(request, pk: int):
    """List, add and change the recipe's inputs. Example: "Attendance" · Database ·
    Tally server › attendance."""
    dataset, recipe = _own_recipe(request, pk)
    editing = None
    if _number(request.GET.get("edit")) and recipe is not None:
        editing = recipe.inputs.filter(pk=_number(request.GET["edit"])).first()
    error = ""
    form = None
    if request.method == "POST":
        form = request.POST
        if request.POST.get("input_id"):
            editing = get_object_or_404(
                RecipeInput, pk=_number(request.POST["input_id"]) or 0, recipe__dataset=dataset
            )
        try:
            with transaction.atomic():  # a refused first input leaves no empty recipe
                recipe, _ = Recipe.objects.get_or_create(
                    dataset=dataset, defaults={"company_key": dataset.company_key}
                )
                saved = _save_input(request, recipe, editing)
        except ValueError as problem:
            error = str(problem)
            logger.warning("Recipe input for %s refused: %s", dataset.name, error)
            recipe = recipe_of(dataset)
        else:
            messages.success(request, f"Saved the input “{saved.label}”.")
            return redirect("findata:recipe_inputs", dataset.id)
    connections = DbConnection.objects.filter(company_key=request.findata_company.key)
    context = {
        "company": request.findata_company,
        "dataset": dataset,
        "recipe": recipe,
        "inputs": list(recipe.inputs.select_related("connection")) if recipe else [],
        "editing": editing,
        "values": _form_values(form, editing),
        "error": error,
        "kinds": RecipeInput.KIND_CHOICES,
        "connections": list(connections) if db_source.servers_allowed() else [],
        "servers_on": db_source.servers_allowed(),
        "api_on": api_source.allowed(),
    }
    return _page(request, "findata/recipe_inputs.html", context, status=400 if error else 200)


def _form_values(form, editing: RecipeInput | None) -> dict:
    """What the input form shows: the posted values, else the input being edited."""
    fields = ("label", "kind", "connection", "source_table", "own_query", "url", "method")
    fields += ("body", "rows_at")
    if form is not None:
        return {name: form.get(name, "") for name in fields}
    values = {name: "" for name in fields} | {"kind": RecipeInput.FILE, "method": "GET"}
    if editing is not None:
        values |= {name: getattr(editing, name) for name in fields if name != "connection"}
        values["connection"] = str(editing.connection_id or "")
    return values


def _save_input(request, recipe: Recipe, editing: RecipeInput | None) -> RecipeInput:
    """Raises ValueError with a plain message."""
    post = request.POST
    label = " ".join(post.get("label", "").split())[:60]
    kind = post.get("kind", RecipeInput.FILE)
    if not label:
        raise ValueError("Give the input a name, e.g. Salary master.")
    if kind not in dict(RecipeInput.KIND_CHOICES):
        raise ValueError("Pick what kind of input it is: File, Database or API.")
    taken = recipe.inputs.exclude(pk=editing.pk if editing else None)
    if any(item.label.casefold() == label.casefold() for item in taken):
        raise ValueError(f"There is already an input called “{label}”. Pick another name.")
    item = editing or RecipeInput(recipe=recipe, position=recipe.inputs.count())
    if editing and editing.label != label and recipe.is_built:
        # The steps name the table: renaming it would break them
        raise ValueError(
            f"The recipe's steps use the name “{editing.label}”. Keep it, or remove the "
            "recipe and build it again."
        )
    item.label, item.kind = label, kind
    if kind == RecipeInput.SERVER:
        if not db_source.servers_allowed():
            raise ValueError("Reading from database servers is switched off here.")
        connection = DbConnection.objects.filter(
            pk=post.get("connection") or 0, company_key=recipe.company_key
        ).first()
        if connection is None:
            raise ValueError("Pick a saved database connection.")
        table, own_query = post.get("source_table", "").strip(), post.get("own_query", "")
        if not table and not own_query.strip():
            raise ValueError("Type the table name, or write your own SELECT query.")
        item.connection, item.source_table, item.own_query = connection, table[:255], own_query
    elif kind == RecipeInput.API:
        if not api_source.allowed():
            raise ValueError("Fetching from an API is switched off here.")
        url = post.get("url", "").strip()
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError("Type the API's full address, starting with https://.")
        item.url, item.rows_at = url[:2000], post.get("rows_at", "").strip()[:255]
        item.method = "POST" if post.get("method") == "POST" else "GET"
        item.body = post.get("body", "") if item.method == "POST" else ""
    try:
        item.save()
    except IntegrityError as error:  # the same name saved in another tab meanwhile
        raise ValueError(f"There is already an input called “{label}”.") from error
    return item


@require_POST
@company_required(upload=True)
def input_delete(request, pk: int, input_id: int):
    dataset, recipe = _own_recipe(request, pk)
    item = get_object_or_404(RecipeInput, pk=input_id, recipe=recipe)
    if recipe.is_built:
        logger.info("Input %s not removed: the recipe is built", item.label)
        messages.error(
            request,
            f"The recipe's steps may use “{item.label}”. Remove the recipe to change its inputs.",
        )
    else:
        item.delete()
        messages.success(request, f"Removed the input “{item.label}”.")
    return redirect("findata:recipe_inputs", dataset.id)


@require_POST
@company_required(upload=True)
def remove(request, pk: int):
    """Back to plain uploads (Check rows …)."""
    dataset, recipe = _own_recipe(request, pk)
    if recipe is not None:
        recipe.delete()
        logger.info("Recipe of %s removed", dataset.name)
        messages.success(request, f"Removed the recipe. {dataset.name} takes plain uploads again.")
    return redirect("findata:upload", dataset.id)


# ---------- run: take the inputs ----------


@require_http_methods(["GET", "POST"])
@company_required(upload=True)
def run(request, pk: int):
    """One box per input. Next = run the recipe; Build / Edit = open Transform Data."""
    dataset, recipe = _own_recipe(request, pk)
    if recipe is None or not recipe.inputs.exists():
        messages.info(request, "Add the recipe's inputs first.")
        return redirect("findata:recipe_inputs", dataset.id)
    items = list(recipe.inputs.select_related("connection"))
    error = ""
    if request.method == "POST":
        action = request.POST.get("action", RUN)
        if action not in (BUILD, EDIT, RUN) or (action == RUN and not recipe.is_built):
            action = BUILD if not recipe.is_built else EDIT
        try:
            upload = _take_inputs(request, dataset, items)
        except uploads.UploadProblems as problem:
            error = problem.problems[0]["text"]
            logger.warning("Recipe run of %s refused: %s", dataset.name, error)
        else:
            return _continue(request, upload, recipe, action)
    context = {
        "company": request.findata_company,
        "dataset": dataset,
        "recipe": recipe,
        "inputs": items,
        "error": error,
        **_as_of_context(request, dataset),
    }
    return _page(request, "findata/recipe_run.html", context, status=400 if error else 200)


def _take_inputs(request, dataset: Dataset, items: list[RecipeInput]) -> Upload:
    """A new upload with this month's inputs saved / read. Raises UploadProblems (and leaves
    nothing behind)."""
    missing = [
        item.label
        for item in items
        if item.kind == RecipeInput.FILE and f"file_{item.id}" not in request.FILES
    ]
    if missing:
        raise uploads.UploadProblems(
            [uploads.problem("Add a file for: " + ", ".join(missing) + ".")]
        )
    as_of = uploads.picked_date(request.POST.get("as_of")) if dataset.is_snapshot else None
    uploads.sweep_stale()
    upload = Upload.objects.create(
        dataset=dataset,
        user=_user(request),
        file_name=f"{dataset.name} (cleaned).csv"[:255],
        source_kind=Upload.FILE,
        as_of_date=as_of,
    )
    try:
        for item in items:
            if item.kind == RecipeInput.FILE:
                recipes.save_file(upload, item, request.FILES[f"file_{item.id}"])
            elif item.kind == RecipeInput.SERVER:
                recipes.pull_database(upload, item, request.POST.get(f"password_{item.id}", ""))
            else:
                recipes.fetch_api(upload, item, request.POST.get(f"headers_{item.id}", ""))
    except BaseException:
        recipes.remove_inputs(upload)
        upload.delete()
        raise
    logger.info("Upload %s: recipe inputs taken for %s", upload.id, dataset.name)
    return upload


def _continue(request, upload: Upload, recipe: Recipe, action: str):
    """Read the inputs; ask about any that don't fit; then run or open Transform Data."""
    frames, issues = recipes.load_inputs(upload, recipe)
    if issues:
        return redirect(reverse("findata:recipe_fix", args=[upload.id]) + f"?then={action}")
    if action == RUN:
        try:
            recipes.run(upload, recipe, frames)
        except recipes.RecipeFailed as failed:
            logger.info("Upload %s: recipe stopped, opening Transform Data: %s", upload.id, failed)
            messages.warning(request, f"{failed} Fix it here, then press “Use this table”.")
            return _open_transform(request, upload, recipe, frames)
        return _straight_to_preview(upload)
    return _open_transform(request, upload, recipe, frames)


def _open_transform(request, upload: Upload, recipe: Recipe, frames: dict):
    try:
        url = open_for_host(
            request,
            frames,
            recipe.steps or None,
            host_name=HOST_NAME,
            context={"upload": upload.id},
            cancel_url=reverse("findata:recipe_cancel", args=[upload.id]),
        )
    except (ServerBusy, recipes.RecipeFailed) as error:
        logger.warning("Upload %s: Transform Data not opened: %s", upload.id, error)
        uploads.cancel(upload)
        messages.error(request, str(error))
        return redirect("findata:recipe_run", upload.dataset_id)
    return redirect(url)


# ---------- an input that doesn't fit ----------


@require_http_methods(["GET", "POST"])
@company_required(upload=True)
def fix(request, upload_id: int):
    """Ask for the sheet / header row / bottom rows of the inputs that didn't fit; the answers
    are remembered on the input for next month."""
    upload = _own_upload(request, upload_id)
    then = request.GET.get("then", RUN)
    recipe = recipe_of(upload.dataset)
    if recipe is None or upload.status != Upload.MAPPING or upload.recipe_used:
        return redirect("findata:upload", upload.dataset_id)
    if request.method == "POST":
        errors = []
        # Only columns that are asked about right now take an answer (not a stale form)
        _, asked = recipes.load_inputs(upload, recipe)
        odd_columns = {
            issue.input.id: {found["column"] for found in issue.odd}
            for issue in asked
            if issue.kind == recipes.ODD
        }
        for item in recipe.inputs.filter(kind=RecipeInput.FILE):
            errors += _take_rows(request.POST, item)
            errors += _take_odd(request.POST, item, odd_columns.get(item.id, set()))
        if errors:
            logger.warning("Upload %s input answers refused: %s", upload.id, errors)
            messages.error(request, " ".join(errors))
        else:
            return _continue(request, upload, recipe, then)
    _, issues = recipes.load_inputs(upload, recipe)
    if not issues:
        return _continue(request, upload, recipe, then)
    # Rows first: an input's odd cells are only known once its rows are right
    asking_rows = any(issue.kind == recipes.ROWS for issue in issues)
    shown = [
        issue
        for issue in issues
        if issue.kind == recipes.OTHER or (issue.kind == recipes.ROWS) == asking_rows
    ]
    for issue in shown:
        issue.picked_key = next(
            (block["key"] for block in issue.blocks if block["sheet"] == issue.input.sheet), "0"
        )
        for block in issue.blocks:  # read back by _take_rows
            block["header_name"] = f"header_{issue.input.id}_{block['key']}"
            block["skip_name"] = f"bottom_{issue.input.id}_{block['key']}"
        issue.fixes = [
            odd_block(
                f"odd_{issue.input.id}_{number}",
                found["column"],
                found["kind"],
                found["bad_values"],
                TRANSFORM_CHOICES,
            )
            for number, found in enumerate(issue.odd)
        ]
    context = {
        "company": request.findata_company,
        "dataset": upload.dataset,
        "upload": upload,
        "issues": shown,
        "asking_rows": asking_rows,
        "asking_odd": any(issue.kind == recipes.ODD for issue in shown),
        "then": then,
    }
    return _page(request, "findata/recipe_fix.html", context)


def _take_rows(post, item: RecipeInput) -> list[str]:
    """The row picker's answer for one input: sheet_<id> = the picked sheet's block key,
    header_<id>_<key> / bottom_<id>_<key> its rows, sheetname_<id>_<key> its name."""
    key = post.get(f"sheet_{item.id}")
    if key is None:
        return []  # this input wasn't asked
    try:
        header = int(post.get(f"header_{item.id}_{key}", ""))
        bottom = int(post.get(f"bottom_{item.id}_{key}", "") or 0)
    except ValueError:
        return [f"{item.label}: the header row and rows to skip must be whole numbers."]
    if header < 1 or bottom < 0:
        return [f"{item.label}: pick a header row, and skip 0 or more rows."]
    item.header_row, item.skip_bottom, item.rows_checked = header, bottom, True
    item.sheet = post.get(f"sheetname_{item.id}_{key}", item.sheet)[:255]
    item.save(update_fields=["header_row", "skip_bottom", "sheet", "rows_checked"])
    return []


def _take_odd(post, item: RecipeInput, asked: set[str]) -> list[str]:
    """odd_<id>_<n> = blank / zero / keep for the column named in oddcol_<id>_<n>; only
    columns in `asked` (the ones on the page) are taken."""
    answers = {}
    prefix = f"oddcol_{item.id}_"
    for field_name, column in post.items():
        if field_name.startswith(prefix) and column in asked:
            choice = post.get(f"odd_{item.id}_{field_name.removeprefix(prefix)}", "")
            if choice not in recipes.ODD_INPUT_CHOICES:
                return [f"{item.label}: choose what to do with the odd cells in “{column}”."]
            answers[column] = choice
    if answers:
        item.odd_choices = {**item.odd_choices, **answers}
        item.save(update_fields=["odd_choices"])
    return []


# ---------- back from Transform Data ----------


def take_output(request, recipe: dict, table, context: dict) -> str:
    """Transform Data's RETURN_HOOK: save the recipe, write the output, go on to mapping."""
    company = companies.current_company(request)
    if company is None or not companies.can_upload(request):
        logger.warning("Recipe output refused: no company or no upload permission")
        raise HostRefused("You can't upload into FinData here (pick a company first).")
    upload = (
        Upload.objects.select_related("dataset")
        .filter(pk=context.get("upload"), dataset__company_key=company.key)
        .first()
    )
    if upload is None or upload.status != Upload.MAPPING or upload.recipe_used:
        logger.warning("Recipe output refused: upload %s is not waiting", context.get("upload"))
        raise HostRefused("This upload is no longer waiting (cancelled or done). Start again.")
    saved = recipe_of(upload.dataset)
    labels = {item.label.casefold() for item in saved.inputs.all()} if saved else set()
    unknown = [t["name"] for t in recipe.get("tables", []) if t["name"].casefold() not in labels]
    refusal = ""
    if saved is None:
        refusal = "The dataset's recipe was removed meanwhile. Start again."
    elif len(table) == 0:
        refusal = "This table has no rows. Pick the table to load."
    elif unknown:
        refusal = "These tables are not inputs of the recipe: " + ", ".join(unknown)
    if refusal:
        logger.warning("Recipe output for upload %s refused: %s", upload.id, refusal)
        raise HostRefused(refusal)
    saved.steps = recipe
    saved.save(update_fields=["steps", "updated_at"])
    recipes.write_output(upload, table, recipe)
    logger.info("Recipe of %s saved (%s steps)", upload.dataset.name, saved.step_count)
    return reverse("findata:recipe_continue", args=[upload.id])


@require_http_methods(["GET"])
@company_required(upload=True)
def after_transform(request, upload_id: int):
    upload = _own_upload(request, upload_id)
    if upload.status != Upload.MAPPING or not upload.recipe_used:
        logger.warning("Upload %s: continue refused (status %s)", upload.id, upload.status)
        return HttpResponseBadRequest("This upload is not waiting for its cleaned table.")
    messages.success(request, "Recipe saved. Next month it runs by itself.")
    return _straight_to_preview(upload)


@require_http_methods(["GET"])
@company_required(upload=True)
def cancel(request, upload_id: int):
    """Transform Data's Cancel (it goes back with a plain link, so this is a GET): drops the
    user's own half-started run, only while it has no cleaned output yet."""
    upload = _own_upload(request, upload_id)
    own = upload.user == _user(request)
    if own and upload.status == Upload.MAPPING and not upload.recipe_used:
        uploads.cancel(upload)
        messages.info(request, f"Cancelled. Nothing in {upload.dataset.name} was changed.")
    return redirect("findata:recipe_run", upload.dataset_id)
