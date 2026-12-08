"""Transform Data settings. A host overrides any of them with one block in settings.py:

TRANSFORM_DATA = {"BASE_TEMPLATE": "base.html", "PREVIEW_ROWS": 2000}

File limits and memory (MAX_FILE_MB, MAX_ROWS, SESSION_MEMORY_MB …) are findata.core's:
DATA_CORE = {"MAX_FILE_MB": 20}
"""

from django.conf import settings

DEFAULTS = {
    # Template the pages extend. It must have `title`, `extra_head` and `content` blocks and
    # load htmx 2, Alpine 3, DaisyUI 5 and django-datatable's CSS / JS.
    "BASE_TEMPLATE": "transform_data/base.html",
    # Rows shown in the on-screen preview (the download always has every row).
    "PREVIEW_ROWS": 5000,
    # Recipes: the steps as JSON, no data. With no hooks the user downloads / uploads a
    # .json file. A host can store recipes itself:
    #   RECIPE_SAVE = "myapp.recipes.save"  → save(request, recipe: dict, name) -> str
    #       (the message shown, e.g. "Saved as Monthly sales")
    #   RECIPE_LOAD = "myapp.recipes.load"  → load(request, recipe_id: str) -> dict
    #       (the host's own page links to /transform/recipe/open/?id=7)
    "RECIPE_SAVE": None,
    "RECIPE_LOAD": None,
    "RECIPE_MAX_KB": 512,
    # A recipe remembers where each table came from (file + header row, database, web API).
    # False: passwords and key-like headers / address parts are saved empty (a downloaded
    # recipe file travels). True: kept in plain text, so a replay needs nothing typed.
    "RECIPE_KEEP_SECRETS": False,
    # A host app that opens this page with its own tables (findata.transform.host) gets the
    # chosen table back here: "myapp.recipes.take_output" → see host.py.
    "RETURN_HOOK": None,
    # Split the work by the host's scope, e.g. one set of tables per company:
    #   SCOPE = "myapp.hooks.scope"  → scope(request) -> str (e.g. "acme"; "" = none picked,
    #   then the page asks to pick one: override transform_data/no_scope.html for the words).
    # A host's recipe run (host.py) always gets its own space, so it never wipes this work.
    "SCOPE": None,
    # A template shown at the top of the page, e.g. the host's tabs. It gets `request`.
    "HEADER_TEMPLATE": None,
    # The host's own tables as a source ("🏢 Company data", no login): a module with
    # datasets(request) and read(request, name, max_rows), see company_data.py. Shown when
    # set and "company" is in SOURCES.
    "COMPANY_DATA": None,
    # Saved workspaces (Phase 21): a module with list_url / open / save, see workspaces.py.
    # None = the tables live in memory only, as before.
    "WORKSPACES": None,
    # Where data can come from: tabs on the "Add data" box. Drop one to hide it,
    # e.g. ("file",) for files only. Add "company" with COMPANY_DATA.
    "SOURCES": ("file", "sql", "api"),
    # Databases (read-only). A SQLite file always works when "sql" is on; live
    # MySQL servers need the driver: uv add "findata[mysql]" (PostgreSQL works as is).
    "DB_ALLOW_SERVERS": True,  # False: only SQLite files
    # Like API_BLOCK_INTERNAL: refuses servers inside your network (192.168.x, localhost …)
    # unless listed in DB_ALLOWED_HOSTS. Set False on a private company site.
    "DB_BLOCK_INTERNAL": True,
    # () = any public host. Once you list hosts, ONLY these can be used (public ones too
    # must then be listed), e.g. ("192.168.1.20", "erp.local", "db.example.com").
    "DB_ALLOWED_HOSTS": (),
    "DB_MAX_ROWS": 500_000,  # per table or query
    "DB_QUERY_SECONDS": 60,
    # Web APIs (JSON). Keep API_BLOCK_INTERNAL on for a public site: it refuses addresses
    # inside your network (192.168.x, localhost …) unless listed in API_ALLOWED_HOSTS.
    "API_BLOCK_INTERNAL": True,
    "API_ALLOWED_HOSTS": (),
    "API_TIMEOUT": 30,  # seconds
    "API_MAX_MB": 20,
    # Transform with AI: the user types their own key (kept in memory only, never saved).
    # Drop a provider to hide it; () hides the "Transform with AI" button. OpenAI-compatible
    # also covers local servers (Ollama, LM Studio) and company URLs: addresses are not
    # blocked, so a user can point it at any host the server can reach.
    "AI_PROVIDERS": ("claude", "gemini", "openai"),
    "AI_TIMEOUT": 60,  # seconds to wait for the AI
    # Rows of each table sent with a request when "Send sample rows" is ticked (helps the
    # AI see what a column holds). 0 never sends rows.
    "AI_SAMPLE_ROWS": 5,
    "AI_CHAT_MESSAGES": 10,  # messages of the chat with the AI kept and sent back
}


def get(name: str):
    """One setting, from the host's TRANSFORM_DATA block or the default."""
    return getattr(settings, "TRANSFORM_DATA", {}).get(name, DEFAULTS[name])


def db_limits():
    from findata.core.databases import Limits

    return Limits(
        query_seconds=get("DB_QUERY_SECONDS"),
        max_rows=get("DB_MAX_ROWS"),
        allow_servers=get("DB_ALLOW_SERVERS"),
        allowed_hosts=tuple(get("DB_ALLOWED_HOSTS")),
    )


def api_limits():
    from findata.core.api_fetch import ApiLimits

    return ApiLimits(
        timeout=get("API_TIMEOUT"),
        max_bytes=get("API_MAX_MB") * 1024 * 1024,
        block_internal=get("API_BLOCK_INTERNAL"),
        allowed_hosts=tuple(get("API_ALLOWED_HOSTS")),
        user_agent="transform-data",
    )
