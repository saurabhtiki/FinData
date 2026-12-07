"""findata.core settings (DATA_CORE). A host overrides any of them with one block in settings.py:

DATA_CORE = {"MAX_FILE_MB": 20, "SESSION_MEMORY_MB": 150}
"""

from django.conf import settings

DEFAULTS = {
    "MAX_FILE_MB": 100,
    "MAX_FILES_PER_UPLOAD": 10,
    "MAX_ROWS": 2_000_000,
    "MAX_COLUMNS": 300,
    # Memory one user's data may use. A load that needs more stops with a clear message.
    "SESSION_MEMORY_MB": 1024,
    # Memory all users' data together may use. None = half of the server's RAM.
    "TOTAL_MEMORY_MB": None,
    "IDLE_CLEAR_MINUTES": 30,
    # Values read as blank when types are guessed, e.g. ["NA", "N/A", "-"]. Capitals and spaces
    # don't matter. Never used with keep_text=True (values stay exactly as typed there).
    "BLANK_WORDS": [],
}


def get(name: str):
    """One setting, from the host's DATA_CORE block or the default."""
    return getattr(settings, "DATA_CORE", {}).get(name, DEFAULTS[name])
