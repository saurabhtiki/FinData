"""🎨 Dashboard style of a workspace (Phase 27): the house style every AI-made dashboard follows.

The choices are saved on the workspace (Workspace.dashboard_style, a dict) and written into the
kit's README-for-your-AI.md as plain rules, e.g. "Show negative amounts in red". Charts are left
out on purpose: the AI picks them. An empty style means the AI's own choices.
"""

import base64
import logging

from django import forms

logger = logging.getLogger(__name__)

MAX_LOGO = 200 * 1024  # bytes (Q3)
MAX_RULES = 2_000
YES_NO = [("yes", "Yes"), ("no", "No")]
LOGO_TYPES = {"png": "image/png", "jpg": "image/jpeg", "svg": "image/svg+xml"}


class StyleProblem(Exception):
    """The style can't be saved. The message is shown as it is."""


def _yes_no(label: str, help_text: str) -> forms.ChoiceField:
    # attrs "toggle": the form shows it as a switch (partials/style_field.html)
    return forms.ChoiceField(
        label=label,
        choices=YES_NO,
        initial="no",
        help_text=help_text,
        widget=forms.Select(attrs={"toggle": "yes"}),
    )


class StyleForm(forms.Form):
    filter_position = forms.ChoiceField(
        label="Filter pane",
        choices=[("left", "Left"), ("top", "Top")],
        initial="left",
        help_text="Where the filters sit: a pane on the left, or a bar across the top.",
    )
    filter_hideable = _yes_no("Can be hidden", "A button hides the filter pane to give more room.")
    filter_resizable = _yes_no(
        "Can be resized", "Drag the pane's edge to make it wider or narrower."
    )
    theme_toggle = _yes_no("Light/dark toggle", "A button to switch between light and dark.")
    default_theme = forms.ChoiceField(
        label="Default theme",
        choices=[("light", "Light"), ("dark", "Dark"), ("system", "Follow the computer")],
        initial="system",
        help_text="How the dashboard looks when it opens.",
    )
    table_search = _yes_no("Search box", "A search box on top of every table.")
    table_csv = _yes_no("Download CSV", "A Download CSV button on every table.")
    table_column_filters = _yes_no("Filter on every column", "A filter box under each heading.")
    rows_per_page = forms.TypedChoiceField(
        label="Rows per page",
        choices=[(10, "10"), (25, "25"), (50, "50"), (100, "100")],
        coerce=int,
        initial=25,
        help_text="How many rows a table shows at a time.",
    )
    negatives_red = _yes_no("Negatives in red", "Show amounts below zero in red, e.g. −5,000.")
    number_style = forms.ChoiceField(
        label="Number style",
        choices=[("indian", "1,00,000 (Indian)"), ("international", "100,000")],
        initial="indian",
        help_text="How thousands are grouped.",
    )
    currency = forms.CharField(
        label="Currency symbol",
        max_length=5,
        required=False,
        help_text="Put before amounts, e.g. ₹ or $. Leave empty for none.",
    )
    decimals = forms.TypedChoiceField(
        label="Decimals",
        choices=[(number, str(number)) for number in range(5)],
        coerce=int,
        initial=2,
        help_text="Digits after the point for amounts, e.g. 2 → 1,250.50.",
    )
    show_updated = _yes_no("“Last updated” date", "Show when the data was last refreshed.")
    show_company = _yes_no("Company name in header", "Show the company's name at the top.")
    company_name = forms.CharField(
        label="Company name",
        max_length=100,
        required=False,
        help_text="The name to show. Leave empty to use the workspace's company.",
    )
    other_rules = forms.CharField(
        label="Any other rules",
        max_length=MAX_RULES,
        required=False,
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text="Anything else the AI must follow, e.g. “Use our brand colour #0B5FFF”.",
    )


def read_logo(upload) -> dict:
    """A PNG, JPG or SVG of at most MAX_LOGO bytes, as {"type", "ext", "data" (base64)}.
    Raises StyleProblem."""
    if upload.size > MAX_LOGO:
        raise StyleProblem(
            f"The logo is {upload.size / 1024:.0f} KB; keep it under {MAX_LOGO // 1024} KB."
        )
    content = upload.read()
    head = content[:512].lstrip().lower()
    if content.startswith(b"\x89PNG"):
        ext = "png"
    elif content.startswith(b"\xff\xd8"):
        ext = "jpg"
    elif head.startswith((b"<svg", b"<?xml")) and b"<svg" in content[:4096].lower():
        ext = "svg"
    else:
        raise StyleProblem(f"“{upload.name}” is not a PNG, JPG or SVG image.")
    return {"type": LOGO_TYPES[ext], "ext": ext, "data": base64.b64encode(content).decode()}


def logo_bytes(style: dict) -> tuple[str, bytes] | None:
    """(file name, bytes) of the saved logo, e.g. ("logo.png", b"…"), or None."""
    logo = (style or {}).get("logo")
    if not logo:
        return None
    return f"logo.{logo['ext']}", base64.b64decode(logo["data"])


def logo_data_url(style: dict) -> str:
    logo = (style or {}).get("logo")
    return f"data:{logo['type']};base64,{logo['data']}" if logo else ""


def rules(style: dict, company: str = "") -> list[str]:
    """The style as plain rules for the AI, one per line. Empty when nothing is saved."""
    if not style:
        return []
    said = []

    def yes(key: str) -> bool:
        return style.get(key) == "yes"

    pane = "on the left" if style.get("filter_position") == "left" else "across the top"
    extra = [
        text
        for key, text in (
            ("filter_hideable", "with a button to hide and show it"),
            ("filter_resizable", "that the user can drag wider or narrower"),
        )
        if yes(key)
    ]
    said.append(
        f"Put the filters in a pane {pane}" + (", " + " and ".join(extra) if extra else "") + "."
    )
    theme = {"light": "light", "dark": "dark", "system": "the computer's light/dark setting"}
    said.append(f"Open in the {theme.get(style.get('default_theme'), 'light')} theme.")
    if yes("theme_toggle"):
        said.append("Add a button to switch between light and dark.")
    tables = [
        text
        for key, text in (
            ("table_search", "a search box on top"),
            ("table_csv", "a Download CSV button"),
            ("table_column_filters", "a filter box under every column heading"),
        )
        if yes(key)
    ]
    if tables:
        said.append("Give every table " + ", ".join(tables) + ".")
    said.append(f"Tables show {style.get('rows_per_page', 25)} rows per page, with paging.")
    if style.get("number_style") == "international":
        said.append("Group numbers the international way: 100,000 and 1,000,000 (`en-US`).")
    else:
        said.append("Group numbers the Indian way: 1,00,000 and 10,00,000 (`en-IN`).")
    decimals = style.get("decimals", 2)
    currency = (style.get("currency") or "").strip()
    amount = f"Show amounts with {decimals} decimals"
    said.append(
        amount + (f" and “{currency}” before them, e.g. {currency}1,250.50." if currency else ".")
    )
    if yes("negatives_red"):
        said.append("Show negative amounts in red.")
    if yes("show_updated"):
        said.append("Show “Last updated” with the date and time from `FINDATA_INFO.refreshed`.")
    if yes("show_company"):
        name = (style.get("company_name") or "").strip() or company
        said.append(
            f"Show the company name “{name}” in the header."
            if name
            else "Show the company name in the header."
        )
    if style.get("logo"):
        said.append(
            "Show the logo in the header. It is in this kit as "
            f"`logo.{style['logo']['ext']}`; put it inside the page as the `data:` address in "
            "`logo-data-url.txt` (web addresses are blocked)."
        )
    other = (style.get("other_rules") or "").strip()
    if other:
        said.append("Other rules from the people who use this workspace:\n\n" + other)
    return said
