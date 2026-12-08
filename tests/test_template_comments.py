"""A {# … #} comment works on one line only: split over two, it shows on the page as text."""

from pathlib import Path

TEMPLATES = Path(__file__).resolve().parent.parent / "findata" / "templates"


def test_no_one_line_comment_is_split_over_lines():
    broken = [
        f"{path.relative_to(TEMPLATES)}:{number}"
        for path in TEMPLATES.rglob("*.html")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "{#" in line and "#}" not in line.split("{#", 1)[1]
    ]
    assert broken == [], "Use {% comment %} for comments over many lines: " + ", ".join(broken)
