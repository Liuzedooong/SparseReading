"""A SparseRead ``PdfSource`` backed by a local Docling parse."""

from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass, field
from functools import cached_property
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Literal, Protocol

from sparseread import PdfSnapshot, PdfSourceError

from sparseread_docling.mapping import SNAPSHOT_SCHEMA, snapshot_from_document

_PACKAGES = ("docling", "docling-core", "docling-ibm-models", "docling-parse")


@dataclass(frozen=True, slots=True)
class DoclingOptions:
    """Parsing and mapping options. Every field is part of the fingerprint."""

    do_ocr: bool = False
    force_full_page_ocr: bool = False
    ocr_lang: tuple[str, ...] = ()
    do_table_structure: bool = True
    table_mode: Literal["accurate", "fast"] = "accurate"
    do_cell_matching: bool = True
    artifacts_path: str | None = None
    document_timeout: float | None = None
    allow_partial: bool = False
    table_row_threshold: int = 10
    infer_heading_levels: bool = True


class Converter(Protocol):
    def convert(self, source: Path, *, raises_on_error: bool = ...) -> Any: ...


@dataclass(eq=False)
class DoclingPdfSource:
    """Parse one authorized local PDF with Docling, entirely on this machine.

    The converter and its models load on the first ``open`` and are reused.
    Remote services stay disabled. Replacing ``options`` changes the
    fingerprint, so SparseRead drops every reference to the earlier parse.
    """

    options: DoclingOptions = field(default_factory=DoclingOptions)
    converter: Converter | None = None
    _built: tuple[DoclingOptions, Converter] | None = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    @property
    def fingerprint(self) -> str:
        options = json.dumps(asdict(self.options), sort_keys=True, separators=(",", ":"))
        return f"{SNAPSHOT_SCHEMA}:{self._versions}:{self._layout_model}:{options}"

    def open(self, path: Path) -> PdfSnapshot:
        converter = self._converter()
        try:
            result = converter.convert(path, raises_on_error=False)
        except Exception as exc:  # Docling raises many types; all mean "no usable parse"
            raise PdfSourceError(f"Docling failed to parse PDF: {exc}") from exc
        status = str(getattr(result.status, "value", result.status))
        if status != "success" and not (status == "partial_success" and self.options.allow_partial):
            errors = "; ".join(str(getattr(err, "error_message", err)) for err in getattr(result, "errors", ()) or ())
            raise PdfSourceError(f"Docling conversion {status}" + (f": {errors}" if errors else ""))
        snapshot = snapshot_from_document(
            result.document,
            table_row_threshold=self.options.table_row_threshold,
            infer_heading_levels=self.options.infer_heading_levels,
        )
        if not snapshot.units:
            raise PdfSourceError("Docling found no readable content in the PDF")
        return snapshot

    @cached_property
    def _versions(self) -> str:
        found = []
        for name in _PACKAGES:
            try:
                found.append(f"{name}={version(name)}")
            except PackageNotFoundError:
                found.append(f"{name}=absent")
        return ",".join(found)

    @cached_property
    def _layout_model(self) -> str:
        try:
            from docling.datamodel.pipeline_options import LayoutOptions
        except ImportError:
            return "layout=unknown"
        spec = LayoutOptions().model_spec
        return f"layout={spec.repo_id}@{spec.revision}"

    def _converter(self) -> Converter:
        if self.converter is not None:
            return self.converter
        with self._lock:
            if self._built is None or self._built[0] != self.options:
                self._built = (self.options, build_converter(self.options))
            return self._built[1]


def build_converter(options: DoclingOptions) -> Converter:
    """Create a PDF-only Docling converter for ``options``."""
    try:
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
        from docling.document_converter import DocumentConverter, PdfFormatOption
    except ImportError as exc:
        raise PdfSourceError("DoclingPdfSource requires the docling package") from exc

    pipeline = PdfPipelineOptions(
        do_ocr=options.do_ocr,
        do_table_structure=options.do_table_structure,
        artifacts_path=options.artifacts_path,
        enable_remote_services=False,
        generate_page_images=False,
        generate_picture_images=False,
    )
    if options.document_timeout is not None:
        pipeline.document_timeout = options.document_timeout
    pipeline.table_structure_options.mode = TableFormerMode(options.table_mode)
    pipeline.table_structure_options.do_cell_matching = options.do_cell_matching
    pipeline.ocr_options.force_full_page_ocr = options.force_full_page_ocr
    if options.ocr_lang:
        pipeline.ocr_options.lang = list(options.ocr_lang)
    return DocumentConverter(
        allowed_formats=[InputFormat.PDF],
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline)},
    )
