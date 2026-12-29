"""Map a parsed DoclingDocument into an immutable SparseRead PDF snapshot.

This module only needs ``docling-core``. It never parses a PDF itself, so it
can be tested with documents built in memory.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from docling_core.types.doc import (
    CoordOrigin,
    DocItem,
    DoclingDocument,
    ProvenanceItem,
    SectionHeaderItem,
    TableCell,
    TableItem,
    TextItem,
    TitleItem,
)

from sparseread import PdfLocation, PdfSection, PdfSnapshot, PdfUnit

SNAPSHOT_SCHEMA = "sparseread-docling-v1"

_KINDS = {"title": "heading", "section_header": "heading", "paragraph": "text"}
_NUMBERED = re.compile(r"^\s*(\d+(?:\.\d+)*)\.?\s+\S")


def snapshot_from_document(
    doc: DoclingDocument,
    *,
    table_row_threshold: int = 10,
    infer_heading_levels: bool = True,
) -> PdfSnapshot:
    """Return the body of ``doc`` as reading-order units.

    Each unit keeps the Docling ``self_ref`` as its ref. A table also gets one
    ``table_row`` unit per body row when it has more than ``table_row_threshold``
    body rows; a row ref is ``<table ref>/rows/<grid row index>``.
    """
    items = [item for item, _ in doc.iterate_items() if isinstance(item, DocItem)]
    depths = _heading_depths(items, infer_heading_levels)
    units: list[PdfUnit] = []
    outline: list[PdfSection] = []
    stack: list[tuple[int, str]] = []

    for item in items:
        if isinstance(item, TableItem):
            path = tuple(title for _, title in stack)
            units.extend(_table_units(doc, item, path, table_row_threshold))
            continue
        if not isinstance(item, TextItem):
            continue  # pictures, key-value and form regions carry no text of their own
        text = item.text.strip()
        if not text:
            continue
        if item.self_ref in depths:
            depth = depths[item.self_ref]
            while stack and stack[-1][0] >= depth:
                stack.pop()
            stack.append((depth, text))
            outline.append(PdfSection(item.self_ref, text, len(stack)))
        units.append(PdfUnit(
            item.self_ref,
            text,
            _KINDS.get(str(item.label.value), str(item.label.value)),
            tuple(title for _, title in stack),
            _locations(doc, item.prov, text if text == item.text else None),
        ))

    return PdfSnapshot(f"{SNAPSHOT_SCHEMA};docling-document-{doc.version}", tuple(units), tuple(outline))


def _heading_depths(items: Sequence[DocItem], infer: bool) -> dict[str, int]:
    """Depth of each heading: a title is 0, a section header its level.

    Docling's PDF pipeline reports every section header at level 1. When all
    headers share one level and ``infer`` is set, a numbered header such as
    ``2.1 Scope`` takes the depth of its numbering instead.
    """
    headers = [item for item in items if isinstance(item, SectionHeaderItem) and item.text.strip()]
    flat = infer and len({header.level for header in headers}) <= 1
    depths = {item.self_ref: 0 for item in items if isinstance(item, TitleItem) and item.text.strip()}
    for header in headers:
        match = _NUMBERED.match(header.text) if flat else None
        depths[header.self_ref] = match.group(1).count(".") + 1 if match else header.level
    return depths


def _locations(doc: DoclingDocument, provs: Iterable[ProvenanceItem], text: str | None) -> tuple[PdfLocation, ...]:
    locations = []
    for prov in provs:
        bbox = prov.bbox
        start, end = prov.charspan
        span = (start, end) if text is not None and 0 <= start <= end <= len(text) else None
        locations.append(PdfLocation(
            prov.page_no,
            (bbox.l, bbox.t, bbox.r, bbox.b),
            "bottom_left" if bbox.coord_origin == CoordOrigin.BOTTOMLEFT else "top_left",
            _page_size(doc, prov.page_no),
            span,
        ))
    return tuple(locations)


def _page_size(doc: DoclingDocument, page_no: int) -> tuple[float, float] | None:
    page = doc.pages.get(page_no)
    return (page.size.width, page.size.height) if page is not None else None


def _table_units(doc: DoclingDocument, table: TableItem, path: tuple[str, ...], threshold: int) -> list[PdfUnit]:
    text = table.export_to_markdown(doc=doc).strip()
    if not text:
        return []
    units = [PdfUnit(table.self_ref, text, "table", path, _locations(doc, table.prov, None))]
    grid = table.data.grid
    header_rows = _header_row_count(grid)
    body = range(header_rows, len(grid))
    if len(body) <= threshold:
        return units

    num_cols = max((len(row) for row in grid), default=0)
    labels = _column_labels(grid[:header_rows], max(table.data.num_cols, num_cols))
    section = ""
    for index in body:
        row = grid[index]
        cells = _distinct(row)
        values = [cell.text.strip() for cell in cells]
        if all(cell.row_section for cell in cells if cell.text.strip()) and any(values):
            section = " / ".join(value for value in values if value)
            continue
        parts = [
            f"{labels[col]}: {value}"
            if 0 <= (col := cell.start_col_offset_idx) < len(labels) and labels[col]
            else value
            for cell, value in zip(cells, values)
            if value
        ]
        if not parts:
            continue
        line = " | ".join(parts)
        units.append(PdfUnit(
            f"{table.self_ref}/rows/{index}",
            f"[{section}] {line}" if section else line,
            "table_row",
            path,
            _row_locations(doc, table, cells),
        ))
    return units


def _header_row_count(grid: Sequence[Sequence[TableCell]]) -> int:
    count = 0
    for row in grid:
        if not any(cell.column_header for cell in row):
            break
        count += 1
    return count


def _column_labels(header_rows: Sequence[Sequence[TableCell]], num_cols: int) -> list[str]:
    """One label per column, joining stacked header rows (merged cells repeat)."""
    labels = []
    for col in range(num_cols):
        parts: list[str] = []
        for row in header_rows:
            text = row[col].text.strip() if col < len(row) else ""
            if text and (not parts or parts[-1] != text):
                parts.append(text)
        labels.append(" / ".join(parts))
    return labels


def _distinct(row: Sequence[TableCell]) -> list[TableCell]:
    """Drop the copies of a horizontally merged cell that the grid repeats."""
    seen: set[tuple[int, int]] = set()
    cells = []
    for cell in row:
        key = (cell.start_row_offset_idx, cell.start_col_offset_idx)
        if key not in seen:
            seen.add(key)
            cells.append(cell)
    return cells


def _row_locations(doc: DoclingDocument, table: TableItem, cells: Sequence[TableCell]) -> tuple[PdfLocation, ...]:
    """Bound a row by its cells when the table sits on one page; else give the table's pages."""
    if len(table.prov) != 1:
        return tuple(PdfLocation(prov.page_no, page_size=_page_size(doc, prov.page_no)) for prov in table.prov)
    page = table.prov[0].page_no
    page_size = _page_size(doc, page)
    boxes = [cell.bbox for cell in cells if cell.bbox is not None]
    if not boxes:
        return (PdfLocation(page, page_size=page_size),)
    if len({box.coord_origin for box in boxes}) > 1:
        if page_size is None or page_size[1] <= 0:
            return (PdfLocation(page, page_size=page_size),)
        boxes = [box.to_top_left_origin(page_size[1]) for box in boxes]
    origin = boxes[0].coord_origin
    if origin == CoordOrigin.BOTTOMLEFT:
        bbox = (min(b.l for b in boxes), max(b.t for b in boxes), max(b.r for b in boxes), min(b.b for b in boxes))
    else:
        bbox = (min(b.l for b in boxes), min(b.t for b in boxes), max(b.r for b in boxes), max(b.b for b in boxes))
    return (PdfLocation(page, bbox, "bottom_left" if origin == CoordOrigin.BOTTOMLEFT else "top_left",
                        page_size),)
