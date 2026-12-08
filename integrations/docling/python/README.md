# sparseread-docling

A local [Docling](https://github.com/docling-project/docling) parse as a
SparseRead PDF source. It implements the contract in
[`docs/pdf_source.md`](../../../docs/pdf_source.md): reading order, section
hierarchy, Docling node refs, page and bounding-box provenance, and tables
whose rows keep their headers. Selection, `HintSpec`, the Gate, evidence
closure and fallback stay in SparseRead.

```python
from sparseread import SparseRead, SparseReadConfig
from sparseread_docling import DoclingOptions, DoclingPdfSource

source = DoclingPdfSource(DoclingOptions(do_ocr=False, table_mode="accurate"))
runtime = SparseRead(SparseReadConfig(workspace="/path/to/project", pdf_source=source))
preview = runtime.orchestrator.preview("/path/to/project/report.pdf")
```

Parsing is local and read-only: the converter only accepts PDFs, keeps
`enable_remote_services=False`, and generates no page or picture images.
Models load on the first `open` and are reused. Set `artifacts_path` to a
prefetched model directory for an offline host (`docling-tools models download`).

## Supported versions

| Package | Tested | Declared |
| --- | --- | --- |
| `docling` | 2.95.0 | `>=2.95,<3` |
| `docling-core` | 2.107.1 | `>=2.87,<3` |
| Python | 3.12 | `>=3.11` |

The fingerprint records the installed `docling`, `docling-core`,
`docling-ibm-models` and `docling-parse` versions, the layout model
repository and revision, and every field of `DoclingOptions`. Docling's
default layout model revision is `main`, which is not pinned: point
`artifacts_path` at a fixed model download when parse output must stay
reproducible across machines.

## Options

| Field | Default | Effect |
| --- | --- | --- |
| `do_ocr` | `False` | Run OCR on bitmap regions. Needs an OCR engine (Docling picks one automatically). |
| `force_full_page_ocr` | `False` | OCR every page, ignoring the PDF text layer. Use it for printed or scanned PDFs whose text layer is garbled. |
| `ocr_lang` | `()` | OCR languages, engine-specific codes. |
| `do_table_structure` | `True` | Recognize table cells with TableFormer. Without it, tables come out as text. |
| `table_mode` | `"accurate"` | TableFormer mode, `"accurate"` or `"fast"`. |
| `do_cell_matching` | `True` | Match predicted cells to PDF text cells. |
| `artifacts_path` | `None` | Local model directory. |
| `document_timeout` | `None` | Per-document parse timeout, in seconds. |
| `allow_partial` | `False` | Accept a parse where some pages failed. Off by default, so missing pages never look like a complete document. |
| `table_row_threshold` | `10` | A table with more body rows also gets one `table_row` unit per row. |
| `infer_heading_levels` | `True` | Derive section depth from numbering (`2.1 Scope`) when Docling reports every header at one level. |

Assigning a new `DoclingOptions` to `source.options` changes the fingerprint;
SparseRead then drops refs and ready state from the earlier parse.

## Mapping

- **Units** follow `DoclingDocument.iterate_items()` over the body layer, so
  page headers and footers are left out. Each unit's ref is the Docling
  `self_ref` (`#/texts/12`, `#/tables/0`). Pictures carry no unit; their
  captions are units of kind `caption`.
- **Kinds**: `heading` for the title and section headers, `table`,
  `table_row`, and otherwise the Docling label (`text`, `list_item`,
  `caption`, `footnote`, `code`, `formula`, ...).
- **Section hierarchy**: the title is the outermost level, then section
  header levels. Docling's PDF pipeline reports all section headers at
  level 1, so by default a numbered header takes the depth of its number.
  Unnumbered headers in such a document sit at depth 1. `heading_path` of a
  heading includes the heading itself, and every outline entry points to its
  heading unit.
- **Provenance**: one `PdfLocation` per Docling provenance item, with the
  page number, `(l, t, r, b)` box, its coordinate origin and the page size.
  `char_span` is kept when it falls inside the unit text. A node without
  provenance keeps an empty tuple.
- **Tables**: the `table` unit is the Docling Markdown export of the whole
  table. Beyond `table_row_threshold` body rows, each row also becomes a
  `table_row` unit, ref `<table ref>/rows/<grid row index>`, written as
  `Header: value | Header: value`. Stacked header rows are joined with
  ` / `; a merged header cell labels every column it spans; a vertically
  merged body cell repeats in each row it covers. A row that only holds row
  section cells labels the rows after it as `[Section] ...`. A row's box is
  the union of its cell boxes when the table sits on one page; for a table
  over several pages, rows carry the table's pages without a box.
- `citation_uri` is not set: a local parse has no authoritative URI.

## Known limits

- Docling 2.x does not join a table that continues across a page break: each
  page's part is its own `table` unit. A repeated header row is detected per
  part.
- Reading order is Docling's. Unusual layouts can still interleave columns.
- Remote documents need a separate design for authorization and navigation.

## Tests

```bash
uv venv --python 3.12 integrations/docling/python/.venv
uv pip install --python integrations/docling/python/.venv \
  -e packages/sparseread-core -e "integrations/docling/python[dev]"
integrations/docling/python/.venv/bin/pytest integrations/docling/python/tests -q
```

Mapping and contract tests need only `docling-core` and build their
documents in memory. Real-parse tests generate small layout-heavy PDFs with
PyMuPDF and run Docling on them; they run when `SPARSEREAD_DOCLING_REAL=1`
is set, and download the layout and TableFormer models on first use. They
use the default options above: no OCR, accurate TableFormer, cell matching.
Without `docling-core` installed, the whole module is skipped.
