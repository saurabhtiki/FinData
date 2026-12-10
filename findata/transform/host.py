"""Open this page from a host app (e.g. FinData) and hand one table back.

    from findata.transform.host import open_for_host
    url = open_for_host(
        request,
        {"Salary master": master_df, "Attendance": attendance_df},
        recipe,                       # a saved recipe dict, or None to start with no steps
        host_name="FinData",
        context={"upload": 12},       # given back to RETURN_HOOK unchanged
        cancel_url="/findata/...",
    )
    return redirect(url)

The user cleans the tables, picks one table and clicks "Use this table in FinData". The page
then calls the host's hook (settings.TRANSFORM_DATA["RETURN_HOOK"]):

    def take_output(request, recipe: dict, table: pandas.DataFrame, context: dict) -> str:
        ...                           # save the recipe, use the table
        return "/findata/..."         # where the user goes next

`recipe["outputs"]` is always that one table. Raise HostRefused("plain message") to keep
the user on the page with that message.

Several tables, added by the user here (e.g. My Insights):

    url = open_for_host(request, {}, None, host_name="My Insights", context={},
                        cancel_url="/insights/", several=True,
                        return_hook="my_insights.transform_link.take_tables")

With no tables the page keeps "Add data" (files, databases, web APIs). The user ticks the
tables to send, and the hook gets them all: hook(request, recipe, {name: table}, context),
with `recipe["outputs"]` = the ticked names. `return_hook` (a dotted path) is used for this
open only, so two hosts on one site each get their own; without it RETURN_HOOK is used.
"""

import logging
from urllib.parse import urlencode

import pandas as pd
from django.contrib import messages
from django.urls import reverse

from .downloads import recipe_column_notes, recipe_relationships, recipe_rules
from .recipes import read
from .state import SPACE_FIELD, SPACE_KEY, HostLink, new_run_space, registry

logger = logging.getLogger(__name__)


class HostRefused(Exception):
    """Raised by a host's RETURN_HOOK: the message is shown and the user stays on the page."""


def open_for_host(
    request,
    tables: dict[str, pd.DataFrame],
    recipe: dict | None,
    *,
    host_name: str,
    context: dict,
    cancel_url: str,
    several: bool = False,
    return_hook: str = "",
    sources: dict[str, dict] | None = None,
    notice: str = "",
) -> str:
    """Load the host's tables (and recipe) into a fresh store; returns the page's URL.
    `sources`: table label → how the host read it (`findata.transform.inputs`), so the recipe
    sent back still knows. `notice`: shown at the top, e.g. why a replay stopped.

    Raises RecipeFailed for an unreadable recipe, ServerBusy when memory is full.
    """
    pipeline = read(recipe) if recipe else None
    registry.check_capacity()
    if request.session.get(SPACE_KEY):
        registry.clear(request)  # an earlier, unfinished run is replaced
    # Its own space, carried by the page (one per browser tab): the user's own work is kept.
    space = new_run_space()
    request.session[SPACE_KEY] = space
    store, _ = registry.for_request(request, create=True)
    link = HostLink(
        name=host_name,
        context=dict(context),
        cancel_url=cancel_url,
        recipe_name=pipeline.name if pipeline else "",
        output=pipeline.outputs[0] if pipeline and len(pipeline.outputs) == 1 else "",
        several=several,
        outputs=list(pipeline.outputs) if pipeline and several else [],
        return_hook=return_hook,
        add_data=not tables,
    )
    try:
        store.start_for_host(
            tables,
            pipeline.steps if pipeline else [],
            link,
            recipe_tables=pipeline.tables if pipeline and not tables else None,
            sources=sources,
        )
        store.rules = recipe_rules(recipe)  # the recipe's errors & flags
        store.column_notes = recipe_column_notes(recipe)  # and its column descriptions
        store.relationships = recipe_relationships(recipe)  # and its relationships
    except Exception:  # leave no empty run behind: plain /transform/ opens own work again
        registry.clear(request)
        request.session.pop(SPACE_KEY, None)
        raise
    if notice:
        messages.warning(request, notice)
    logger.info("Opened for %s with %s table(s)", host_name, len(tables))
    output = link.output if link.output and store.table(link.output) else ""
    query = {SPACE_FIELD: space, **({"table": output} if output else {})}
    return f"{reverse('transform_data:home')}?{urlencode(query)}"
