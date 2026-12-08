"""Docling-backed PDF source for SparseRead."""

from sparseread_docling.mapping import snapshot_from_document
from sparseread_docling.source import DoclingOptions, DoclingPdfSource, build_converter

__version__ = "0.1.0"

__all__ = ["DoclingOptions", "DoclingPdfSource", "build_converter", "snapshot_from_document", "__version__"]
