import io

import openpyxl
import pytest
from django.conf import settings
from django.test import override_settings

from findata.core.store import DataStore


@pytest.fixture
def workspace():
    """A fresh store (named `workspace` so tests copied from My Insights read the same)."""
    store = DataStore()
    yield store
    store.close()


def csv_bytes(*lines: str, encoding: str = "utf-8") -> bytes:
    return ("\n".join(lines) + "\n").encode(encoding)


def excel_bytes(sheets: dict[str, list[list]]) -> bytes:
    """A workbook: {"Sheet name": [row, row, ...]} (a sheet with [] is left empty)."""
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for sheet_name, rows in sheets.items():
        sheet = workbook.create_sheet(sheet_name)
        for row in rows:
            sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def core_settings(**changes):
    """override_settings for a few DATA_CORE values, keeping the others."""
    return override_settings(DATA_CORE={**settings.DATA_CORE, **changes})
