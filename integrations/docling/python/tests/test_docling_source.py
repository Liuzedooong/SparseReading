from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("docling_core")

from docling_core.types.doc import (  # noqa: E402
    BoundingBox,
    ContentLayer,
    CoordOrigin,
    DocItemLabel,
    DoclingDocument,
    ProvenanceItem,
    Size,
    TableCell,
    TableData,
)

from sparseread import PdfLocation, SparseRead  # noqa: E402
from sparseread_docling import DoclingOptions, DoclingPdfSource, snapshot_from_document  # noqa: E402

COLLECT = {"goal": "Find the project owner", "slots": [{"id": "owner", "question": "Who is the owner?"}]}
REVENUE = {"goal": "Revenue for 2031", "slots": [{"id": "revenue", "question": "What is the Revenue in 2031?"}]}


def _prov(page: int, box: tuple[float, float, float, float], length: int = 0) -> ProvenanceItem:
    left, top, right, bottom = box
    return ProvenanceItem(
        page_no=page,
        bbox=BoundingBox(l=left, t=top, r=right, b=bottom, coord_origin=CoordOrigin.BOTTOMLEFT),
        charspan=(0, length),
    )


def _text(doc: DoclingDocument, text: str, page: int = 1, box=(50.0, 700.0, 280.0, 680.0), label=DocItemLabel.TEXT):
    return doc.add_text(label=label, text=text, prov=_prov(page, box, len(text)))


def _cell(text: str, row: int, col: int, *, rows: int = 1, cols: int = 1, header: bool = False,
          section: bool = False, box: tuple[float, float, float, float] | None = None) -> TableCell:
    return TableCell(
        text=text, row_span=rows, col_span=cols,
        start_row_offset_idx=row, end_row_offset_idx=row + rows,
        start_col_offset_idx=col, end_col_offset_idx=col + cols,
        column_header=header, row_section=section,
        bbox=BoundingBox(l=box[0], t=box[1], r=box[2], b=box[3], coord_origin=CoordOrigin.TOPLEFT) if box else None,
    )


def _revenue_table(doc: DoclingDocument, years: range, provs: list[ProvenanceItem]) -> None:
    cells = [
        _cell("Year", 0, 0, rows=2, header=True),
        _cell("Revenue", 0, 1, cols=2, header=True),
        _cell("EUR m", 1, 1, header=True),
        _cell("Growth %", 1, 2, header=True),
        _cell("Forecast", 2, 0, cols=3, section=True),
    ]
    for offset, year in enumerate(years):
        row = 3 + offset
        top = 120.0 + 14 * offset
        cells += [
            _cell(str(year), row, 0, box=(60.0, top, 100.0, top + 12)),
            _cell(str(10 + offset), row, 1, box=(110.0, top, 160.0, top + 12)),
            _cell(f"{offset}.0", row, 2, box=(170.0, top, 220.0, top + 12)),
        ]
    table = doc.add_table(data=TableData(table_cells=cells, num_rows=3 + len(years), num_cols=3), prov=provs[0])
    table.prov.extend(provs[1:])


def _document(owner: str = "Ada", *, rows: int = 12) -> DoclingDocument:
    doc = DoclingDocument(name="fixture")
    for page in (1, 2):
        doc.add_page(page_no=page, size=Size(width=612.0, height=792.0))
    doc.add_title(text="Annual report", prov=_prov(1, (50.0, 760.0, 560.0, 740.0), 13))
    doc.add_heading(text="1 Results", level=1, prov=_prov(1, (50.0, 730.0, 280.0, 715.0), 9))
    doc.add_heading(text="1.1 Owners", level=1, prov=_prov(1, (50.0, 710.0, 280.0, 695.0), 10))
    _text(doc, f"Owner: {owner}")
    doc.add_heading(text="1.2 Finance", level=1, prov=_prov(1, (50.0, 650.0, 280.0, 635.0), 11))
    _revenue_table(doc, range(2026, 2026 + rows), [_prov(1, (50.0, 600.0, 560.0, 300.0)), _prov(2, (50.0, 760.0, 560.0, 600.0))])
    doc.add_heading(text="Appendix", level=1, prov=_prov(2, (50.0, 500.0, 280.0, 485.0), 8))
    doc.add_text(label=DocItemLabel.TEXT, text="Unrelated details without provenance.")
    doc.add_text(label=DocItemLabel.PAGE_FOOTER, text="Page 2", prov=_prov(2, (300.0, 20.0, 320.0, 10.0), 6),
                 content_layer=ContentLayer.FURNITURE)
    return doc


# --- Mapping -----------------------------------------------------------------


def test_two_columns_keep_docling_reading_order_over_geometry() -> None:
    doc = DoclingDocument(name="columns")
    doc.add_page(page_no=1, size=Size(width=612.0, height=792.0))
    left_top, left_bottom = (40.0, 700.0, 290.0, 600.0), (40.0, 590.0, 290.0, 500.0)
    right_top = (320.0, 700.0, 570.0, 600.0)
    _text(doc, "Left column, first paragraph.", box=left_top)
    _text(doc, "Left column, second paragraph.", box=left_bottom)
    _text(doc, "Right column, first paragraph.", box=right_top)

    units = snapshot_from_document(doc).units
    assert [unit.text for unit in units] == [
        "Left column, first paragraph.", "Left column, second paragraph.", "Right column, first paragraph.",
    ]
    assert [unit.ref for unit in units] == ["#/texts/0", "#/texts/1", "#/texts/2"]
    assert units[2].provenance == (PdfLocation(1, right_top, "bottom_left", (612.0, 792.0), (0, 30)),)


def test_nested_sections_from_numbering_when_docling_levels_are_flat() -> None:
    snapshot = snapshot_from_document(_document())
    by_text = {unit.text: unit for unit in snapshot.units}
    assert by_text["Owner: Ada"].heading_path == ("Annual report", "1 Results", "1.1 Owners")
    assert by_text["1.2 Finance"].heading_path == ("Annual report", "1 Results", "1.2 Finance")
    assert by_text["Unrelated details without provenance."].heading_path == ("Annual report", "Appendix")
    assert [(s.title, s.level) for s in snapshot.outline] == [
        ("Annual report", 1), ("1 Results", 2), ("1.1 Owners", 3), ("1.2 Finance", 3), ("Appendix", 2),
    ]
    refs = {unit.ref: unit.kind for unit in snapshot.units}
    assert all(refs[section.ref] == "heading" for section in snapshot.outline)

    flat = snapshot_from_document(_document(), infer_heading_levels=False)
    assert next(u for u in flat.units if u.text == "Owner: Ada").heading_path == ("Annual report", "1.1 Owners")


def test_explicit_docling_levels_win_over_numbering() -> None:
    doc = DoclingDocument(name="levels")
    doc.add_heading(text="2 Methods", level=1)
    doc.add_heading(text="Data", level=2)
    doc.add_heading(text="9.9.9 Cleaning", level=3)
    doc.add_heading(text="Results", level=1)
    doc.add_text(label=DocItemLabel.TEXT, text="Body.")
    snapshot = snapshot_from_document(doc)
    assert [(s.title, s.level) for s in snapshot.outline] == [
        ("2 Methods", 1), ("Data", 2), ("9.9.9 Cleaning", 3), ("Results", 1),
    ]
    assert snapshot.units[-1].heading_path == ("Results",)


def test_merged_headers_and_multi_page_table_rows_keep_their_headers() -> None:
    snapshot = snapshot_from_document(_document())
    table = next(unit for unit in snapshot.units if unit.kind == "table")
    assert table.ref == "#/tables/0"
    assert table.heading_path == ("Annual report", "1 Results", "1.2 Finance")
    assert [location.page for location in table.provenance] == [1, 2]
    assert all(location.char_span is None for location in table.provenance)
    assert "Revenue" in table.text and "| 2037" in table.text

    rows = [unit for unit in snapshot.units if unit.kind == "table_row"]
    assert len(rows) == 12
    assert rows[0].ref == "#/tables/0/rows/3"
    assert rows[0].text == "[Forecast] Year: 2026 | Revenue / EUR m: 10 | Revenue / Growth %: 0.0"
    assert rows[0].heading_path == table.heading_path
    assert [location.page for location in rows[0].provenance] == [1, 2]
    assert all(location.bbox is None for location in rows[0].provenance)


def test_single_page_table_row_box_is_the_union_of_its_cells() -> None:
    doc = DoclingDocument(name="one-page")
    doc.add_page(page_no=1, size=Size(width=612.0, height=792.0))
    _revenue_table(doc, range(2026, 2040), [_prov(1, (50.0, 600.0, 560.0, 300.0))])
    row = next(unit for unit in snapshot_from_document(doc).units if unit.kind == "table_row")
    assert row.provenance == (PdfLocation(1, (60.0, 120.0, 220.0, 132.0), "top_left", (612.0, 792.0)),)


def test_mixed_origin_row_box_falls_back_to_page_only_when_page_is_unsized() -> None:
    def build(sized: bool) -> DoclingDocument:
        doc = DoclingDocument(name="mixed-origins")
        if sized:
            doc.add_page(page_no=1, size=Size(width=612.0, height=792.0))
        top_left = _cell("2026", 1, 0, box=(60.0, 120.0, 100.0, 132.0))
        bottom_left = TableCell(
            text="10", row_span=1, col_span=1,
            start_row_offset_idx=1, end_row_offset_idx=2,
            start_col_offset_idx=1, end_col_offset_idx=2,
            bbox=BoundingBox(l=110.0, t=672.0, r=160.0, b=660.0, coord_origin=CoordOrigin.BOTTOMLEFT),
        )
        cells = [_cell("Year", 0, 0, header=True), _cell("EUR m", 0, 1, header=True), top_left, bottom_left]
        doc.add_table(data=TableData(table_cells=cells, num_rows=2, num_cols=2), prov=_prov(1, (50.0, 700.0, 560.0, 300.0)))
        return doc

    unsized_row = next(u for u in snapshot_from_document(build(False), table_row_threshold=0).units if u.kind == "table_row")
    assert unsized_row.provenance == (PdfLocation(1),)

    sized_row = next(u for u in snapshot_from_document(build(True), table_row_threshold=0).units if u.kind == "table_row")
    assert sized_row.provenance == (PdfLocation(1, (60.0, 120.0, 160.0, 132.0), "top_left", (612.0, 792.0)),)


def test_irregular_table_column_offset_falls_back_to_unlabeled_value() -> None:
    from sparseread_docling.mapping import _table_units

    doc = DoclingDocument(name="irregular-cols")
    cells = [
        _cell("Year", 0, 0, header=True),
        _cell("2026", 1, 0),
        _cell("extra", 1, 1),
    ]
    table = doc.add_table(data=TableData(table_cells=cells, num_rows=2, num_cols=2))
    grid = [list(row) for row in table.data.grid]
    object.__setattr__(grid[1][1], "start_col_offset_idx", 5)
    fake_table = SimpleNamespace(
        self_ref=table.self_ref,
        prov=table.prov,
        export_to_markdown=lambda doc=None: "| Year |\n| --- |\n| 2026 |",
        data=SimpleNamespace(grid=grid, num_cols=1),
    )
    units = _table_units(doc, fake_table, ("Results",), threshold=0)
    row = next(unit for unit in units if unit.kind == "table_row")
    assert row.text == "Year: 2026 | extra"


def test_small_table_stays_one_unit() -> None:
    snapshot = snapshot_from_document(_document(rows=3))
    assert not [unit for unit in snapshot.units if unit.kind == "table_row"]
    assert snapshot_from_document(_document(rows=3), table_row_threshold=2).units[-3].kind == "table_row"


def test_missing_provenance_and_furniture() -> None:
    doc = _document()
    doc.add_text(label=DocItemLabel.TEXT, text="On a page Docling did not size.", prov=_prov(9, (1.0, 2.0, 3.0, 4.0), 999))
    units = snapshot_from_document(doc).units
    bare = next(unit for unit in units if unit.text.startswith("Unrelated"))
    assert bare.provenance == ()
    unsized = units[-1]
    assert unsized.provenance == (PdfLocation(9, (1.0, 2.0, 3.0, 4.0), "bottom_left", None, None),)
    assert all(unit.text != "Page 2" for unit in units)


def test_mapping_is_deterministic_and_versioned() -> None:
    first, second = snapshot_from_document(_document()), snapshot_from_document(_document())
    assert first == second
    assert first.version.startswith("sparseread-docling-v1;docling-document-")


# --- Source contract through the SparseRead runtime ---------------------------


class FakeConverter:
    """Stands in for DocumentConverter: the owner name comes from the file bytes."""

    def __init__(self) -> None:
        self.calls: list[Path] = []
        self.status = "success"
        self.rows = 12

    def convert(self, source: Path, *, raises_on_error: bool = True):
        assert raises_on_error is False
        self.calls.append(source)
        owner = source.read_text().removeprefix("%PDF-").strip()
        if self.status == "raise":
            raise RuntimeError("layout model crashed")
        errors = [SimpleNamespace(error_message="page 2 failed")] if self.status != "success" else []
        return SimpleNamespace(status=self.status, document=_document(owner, rows=self.rows), errors=errors)


@pytest.fixture
def pdf(tmp_path: Path) -> Path:
    path = tmp_path / "report.pdf"
    path.write_text("%PDF-Ada" + " " * 5000)
    return path


def _replace_same_size(pdf: Path, owner: str) -> None:
    before = pdf.stat()
    pdf.write_text(f"%PDF-{owner}" + " " * 5000)
    os.utime(pdf, ns=(before.st_atime_ns, before.st_mtime_ns))


def test_one_parse_serves_preview_focus_collect_and_raw(pdf: Path) -> None:
    converter = FakeConverter()
    sro = SparseRead(workspace=pdf.parent, pdf_source=DoclingPdfSource(converter=converter)).orchestrator
    preview = sro.preview(str(pdf)).to_dict()
    structure = preview["structure"]
    assert structure["parse_version"]
    assert {"ref": "#/texts/2", "title": "1.1 Owners", "level": 3} in structure["outline"]
    target = {"artifact_id": preview["artifact_id"]}

    focus = sro.read(target, "focus", {"goal": "Find the project owner", "needles": ["Owner"]}).to_dict()
    block = next(block for block in focus["evidence"] if block["anchor"] == "#/texts/3")
    origin = block["source"]
    assert origin["parse_version"] == structure["parse_version"]
    assert origin["heading_path"] == ["Annual report", "1 Results", "1.1 Owners"]
    assert origin["provenance"][0]["page"] == 1

    slot = sro.read(target, "collect", COLLECT).to_dict()["slot_digest"]["slots"][0]
    assert slot["candidate"] == "Ada" and slot["source"] == origin
    raw = sro.raw(preview["raw_ref"], selector="#/tables/0/rows/3")
    assert raw["content"].startswith("[Forecast] Year: 2026")
    assert sro.raw(preview["raw_ref"], selector="#/texts/3")["content"] == "Owner: Ada"
    assert converter.calls == [pdf]


@pytest.mark.parametrize("change", ["same-size bytes", "options"])
def test_change_cannot_revive_refs_or_ready_state(pdf: Path, change: str) -> None:
    converter = FakeConverter()
    source = DoclingPdfSource(converter=converter)
    sro = SparseRead(workspace=pdf.parent, pdf_source=source).orchestrator
    preview = sro.preview(str(pdf))
    target, context = {"artifact_id": preview.artifact_id}, {"goal": "selective_read"}
    assert sro.read(target, "collect", COLLECT, context).slot_digest["overall_status"] == "review_candidates"
    assert sro.current_episode().status == "open"

    if change == "options":
        source.options = replace(source.options, table_mode="fast")
    else:
        _replace_same_size(pdf, "Eve")
    assert "stale raw_ref" in sro.raw(preview.raw_ref)["error"]
    assert "stale PDF source" in sro.read(target, "collect", COLLECT, context).error
    assert sro.current_episode().status == "open"

    refreshed = sro.preview(str(pdf))
    assert refreshed.raw_ref != preview.raw_ref
    pack = sro.read(target, "collect", COLLECT, context)
    assert "guard" not in pack.slot_digest
    assert pack.slot_digest["slots"][0]["candidate"] == (
        "Eve" if change != "options" else "Ada")
    assert "stale raw_ref" in sro.raw(preview.raw_ref)["error"]
    assert len(converter.calls) == 2


@pytest.mark.parametrize("failure", ["raise", "failure", "partial_success"])
def test_parser_error_publishes_nothing_and_revives_nothing(pdf: Path, failure: str) -> None:
    converter = FakeConverter()
    sro = SparseRead(workspace=pdf.parent, pdf_source=DoclingPdfSource(converter=converter)).orchestrator
    preview = sro.preview(str(pdf))
    target, context = {"artifact_id": preview.artifact_id}, {"goal": "selective_read"}
    assert sro.read(target, "collect", COLLECT, context).slot_digest["overall_status"] == "review_candidates"

    _replace_same_size(pdf, "Eve")
    converter.status = failure
    failed = sro.preview(str(pdf))
    assert not failed.raw_ref
    assert ("layout model crashed" if failure == "raise" else failure) in failed.error
    assert "stale raw_ref" in sro.raw(preview.raw_ref)["error"]
    assert "guard" not in (sro.read(target, "collect", COLLECT, context).slot_digest or {})
    assert sro.current_episode().status == "open"


def test_partial_parse_is_accepted_only_when_allowed(pdf: Path) -> None:
    converter = FakeConverter()
    converter.status = "partial_success"
    source = DoclingPdfSource(DoclingOptions(allow_partial=True), converter=converter)
    assert source.open(pdf).units


def test_value_inside_a_table_is_not_complete_evidence(pdf: Path) -> None:
    sro = SparseRead(workspace=pdf.parent, pdf_source=DoclingPdfSource(converter=FakeConverter())).orchestrator
    preview = sro.preview(str(pdf))
    pack = sro.read({"artifact_id": preview.artifact_id}, "collect", REVENUE)
    slot = pack.slot_digest["slots"][0]
    assert pack.slot_digest["overall_status"] == "review_candidates"
    assert slot["status"] == "candidate" and slot["candidate"] == ""
    assert slot["source"]["kind"] in {"table", "table_row"}
    assert slot["source"]["ref"] in pack.slot_digest["source_excerpts"]


def test_fingerprint_is_cheap_and_tracks_every_option(pdf: Path) -> None:
    converter = FakeConverter()
    source = DoclingPdfSource(converter=converter)
    base = source.fingerprint
    assert "docling=" in base and "docling-core=" in base and "layout=" in base
    for name, value in [("do_ocr", True), ("force_full_page_ocr", True), ("ocr_lang", ("fr",)),
                        ("do_table_structure", False), ("table_mode", "fast"), ("do_cell_matching", False),
                        ("artifacts_path", "/models"), ("document_timeout", 30.0), ("allow_partial", True),
                        ("table_row_threshold", 3), ("infer_heading_levels", False)]:
        assert DoclingPdfSource(replace(DoclingOptions(), **{name: value})).fingerprint != base, name
    assert source.fingerprint == base and not converter.calls


# --- Real Docling parses ------------------------------------------------------

real = pytest.mark.skipif(not os.environ.get("SPARSEREAD_DOCLING_REAL"), reason="set SPARSEREAD_DOCLING_REAL=1")


@pytest.fixture(scope="module")
def real_source() -> DoclingPdfSource:
    pytest.importorskip("docling")
    return DoclingPdfSource()


@real
def test_real_parse_of_layout_heavy_pdf(tmp_path: Path, real_source: DoclingPdfSource) -> None:
    from fixtures import layout_heavy_pdf

    snapshot = real_source.open(layout_heavy_pdf(tmp_path / "layout.pdf"))
    texts = [unit.text for unit in snapshot.units]
    order = [next(i for i, text in enumerate(texts) if text.startswith(prefix))
             for prefix in ("Alpha left", "Bravo left", "Charlie right", "Delta right")]
    assert order == sorted(order), texts

    detail = next(unit for unit in snapshot.units if unit.text.startswith("Bravo left"))
    assert detail.heading_path[-2:] == ("2 Methods", "2.1 Sampling")
    assert detail.provenance and detail.provenance[0].page == 1 and detail.provenance[0].bbox

    rows = [unit for unit in snapshot.units if unit.kind == "table_row"]
    assert rows, [unit.kind for unit in snapshot.units]
    assert any("Region: North" in row.text and "Units: " in row.text for row in rows), [r.text for r in rows]
    assert {location.page for row in rows for location in row.provenance} == {2, 3}
    assert all(row.text.startswith("Region: ") for row in rows), "the repeated header on page 3 labels its rows too"

    again = real_source.open(tmp_path / "layout.pdf")
    assert again == snapshot
