"""Small layout-heavy PDFs, generated with PyMuPDF so no binary is committed."""

from __future__ import annotations

from pathlib import Path

FILLER = ("The survey team recorded each observation twice and reconciled the two "
          "notebooks at the end of the day before any figure entered the ledger. ")
REGIONS = ("North", "South", "East", "West")


def layout_heavy_pdf(path: Path) -> Path:
    """Page 1: two columns under numbered nested sections. Pages 2-3: a table
    over a page break, its header row repeated on the second page."""
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=612, height=792)
    page.insert_text((50, 70), "Field study of regional sales", fontsize=18)
    left = [("1 Introduction", "Alpha left. "), ("2 Methods", None), ("2.1 Sampling", "Bravo left. ")]
    right = [(None, "Charlie right. "), (None, "Delta right. ")]
    for column, x in ((left, 50), (right, 322)):
        y = 100.0
        for heading, body in column:
            if heading:
                page.insert_text((x, y + 14), heading, fontsize=13)
                y += 26
            if body:
                page.insert_textbox(pymupdf.Rect(x, y, x + 240, y + 150), body + FILLER * 3, fontsize=10)
                y += 160

    rows = [(REGIONS[i % 4], str(100 + 7 * i), f"{3 + i * 0.25:.2f}") for i in range(40)]
    for number, chunk in ((2, rows[:24]), (3, rows[24:])):
        page = doc.new_page(width=612, height=792)
        top = 50.0
        if number == 2:
            page.insert_text((50, 60), "3 Results", fontsize=13)
            top = 80.0
        _table(page, top, [("Region", "Units", "Price")] + chunk)
    doc.save(path)
    doc.close()
    return path


def _table(page, top: float, rows: list[tuple[str, str, str]]) -> None:
    import pymupdf

    xs, height = (60.0, 220.0, 380.0, 540.0), 22.0
    for index, row in enumerate(rows):
        y = top + index * height
        for col, text in enumerate(row):
            rect = pymupdf.Rect(xs[col], y, xs[col + 1], y + height)
            page.draw_rect(rect, color=(0, 0, 0), width=0.6)
            page.insert_textbox(rect + (6, 5, -6, 0), text, fontsize=10)
