# TEMPORARY (Phase 15, step 1): transform-data still imports `data_core`. Point it at
# findata.core so there is one copy of the loader. Deleted in step 2.
import importlib as _importlib
import sys as _sys

_sys.modules["data_core"] = _importlib.import_module("findata.core")
for _name in (
    "api_fetch",
    "conf",
    "databases",
    "fixes",
    "formula",
    "frames",
    "json_loading",
    "loading",
    "store",
    "uploads",
):
    _sys.modules[f"data_core.{_name}"] = _importlib.import_module(f"findata.core.{_name}")
