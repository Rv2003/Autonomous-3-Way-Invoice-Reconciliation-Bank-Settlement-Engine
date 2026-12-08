"""OCR provider interface and digital PDF text-block adapter.

This module defines the pluggable ``OCRProvider`` boundary between Member 1's
OCR engine (e.g., PaddleOCR, DocTR, EasyOCR) and Member 2's classification and
extraction pipeline. Digital PDFs are supported out of the box via
``PyMuPDFOCRProvider``; scanned PDFs and image uploads raise
``OCRNotConfiguredError`` until an OCR provider is supplied or registered.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional, Protocol, runtime_checkable

from app.schemas.extraction import OCRBlock

try:
    import fitz  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - handled cleanly at runtime if PyMuPDF is absent
    fitz = None


IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
)


class OCRNotConfiguredError(RuntimeError):
    """Raised when image or scanned-PDF input requires Member 1's OCR provider."""


@runtime_checkable
class OCRProvider(Protocol):
    """Protocol for pluggable OCR engines producing ``OCRBlock`` instances.

    Member 1 can implement this interface using PaddleOCR, DocTR, EasyOCR, or
    any other pretrained OCR backend and pass it into ``extract_ocr_blocks``
    without modifying Member 2's downstream extraction pipeline.
    """

    def extract_blocks(self, file_bytes: bytes, filename: str) -> list[OCRBlock]:
        """Extract positioned text blocks from raw document bytes."""
        ...


class PyMuPDFOCRProvider:
    """Digital PDF text-block extractor powered by PyMuPDF (``fitz``).

    Extracts word-level (default) or span-level ``OCRBlock`` entries with
    1-indexed page numbers, absolute ``[x, y, width, height]`` bounding boxes,
    page dimensions, and a configurable baseline confidence score.
    """

    def __init__(
        self,
        *,
        default_confidence: float = 0.95,
        granularity: Literal["words", "spans"] = "words",
    ) -> None:
        if not 0.0 <= default_confidence <= 1.0:
            raise ValueError("default_confidence must be within [0.0, 1.0]")
        if granularity not in ("words", "spans"):
            raise ValueError("granularity must be either 'words' or 'spans'")
        self.default_confidence = float(default_confidence)
        self.granularity = granularity

    def extract_blocks(self, file_bytes: bytes, filename: str) -> list[OCRBlock]:
        """Extract ``OCRBlock`` objects from a digital PDF document.

        Raises:
            OCRNotConfiguredError: If the uploaded file is an image or a
                scanned/image-only PDF that yields zero embedded text blocks.
            ValueError: If the file is empty, unsupported, or unreadable as PDF.
            RuntimeError: If PyMuPDF (``fitz``) is not installed.
        """
        suffix = Path(filename or "").suffix.lower()

        if suffix in IMAGE_EXTENSIONS:
            raise OCRNotConfiguredError(
                f"Image file '{filename}' requires an OCR engine. "
                "Register Member 1's pretrained OCR provider (e.g., PaddleOCR, "
                "DocTR, or EasyOCR) implementing OCRProvider to process image inputs."
            )

        if not file_bytes:
            raise ValueError(f"Uploaded file '{filename}' is empty.")

        is_pdf = suffix == ".pdf" or file_bytes.lstrip()[:5] == b"%PDF-"
        if not is_pdf:
            raise ValueError(
                f"Unsupported file format for '{filename}'. "
                "Provide a digital PDF or register an OCRProvider for image files."
            )

        if fitz is None:
            raise RuntimeError(
                "PyMuPDF ('fitz') is not installed. Install dependencies from "
                "ai-service/requirements.txt to enable digital PDF extraction."
            )

        blocks: list[OCRBlock] = []
        try:
            with fitz.open(stream=file_bytes, filetype="pdf") as document:
                for page_index, page in enumerate(document, start=1):
                    page_width = float(page.rect.width) if page.rect.width > 0 else None
                    page_height = float(page.rect.height) if page.rect.height > 0 else None

                    if self.granularity == "spans":
                        blocks.extend(
                            self._extract_page_spans(
                                page=page,
                                page_number=page_index,
                                page_width=page_width,
                                page_height=page_height,
                            )
                        )
                    else:
                        blocks.extend(
                            self._extract_page_words(
                                page=page,
                                page_number=page_index,
                                page_width=page_width,
                                page_height=page_height,
                            )
                        )
        except OCRNotConfiguredError:
            raise
        except Exception as exc:
            raise ValueError(f"Failed to read PDF '{filename}': {exc}") from exc

        if not blocks:
            raise OCRNotConfiguredError(
                f"PDF '{filename}' contains no extractable text layer (likely a "
                "scanned or image-only PDF). Register Member 1's pretrained OCR "
                "provider (e.g., PaddleOCR, DocTR, or EasyOCR) implementing "
                "OCRProvider for scanned/image inputs."
            )

        return blocks

    def _extract_page_words(
        self,
        *,
        page: object,
        page_number: int,
        page_width: Optional[float],
        page_height: Optional[float],
    ) -> list[OCRBlock]:
        """Extract word-level ``OCRBlock`` items from a single PyMuPDF page."""
        page_blocks: list[OCRBlock] = []
        words = page.get_text("words")  # type: ignore[attr-defined]
        for entry in words:
            x0, y0, x1, y1, raw_text = entry[0], entry[1], entry[2], entry[3], entry[4]
            text = str(raw_text).strip()
            if not text:
                continue

            bbox = self._rect_to_xywh(x0, y0, x1, y1)
            page_blocks.append(
                OCRBlock(
                    text=text,
                    page=page_number,
                    bbox=bbox,
                    confidence=self.default_confidence,
                    page_width=page_width,
                    page_height=page_height,
                )
            )
        return page_blocks

    def _extract_page_spans(
        self,
        *,
        page: object,
        page_number: int,
        page_width: Optional[float],
        page_height: Optional[float],
    ) -> list[OCRBlock]:
        """Extract span-level ``OCRBlock`` items from a single PyMuPDF page."""
        page_blocks: list[OCRBlock] = []
        text_dict = page.get_text("dict")  # type: ignore[attr-defined]
        for block in text_dict.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    text = str(span.get("text", "")).strip()
                    if not text:
                        continue
                    x0, y0, x1, y1 = span["bbox"]
                    bbox = self._rect_to_xywh(x0, y0, x1, y1)
                    page_blocks.append(
                        OCRBlock(
                            text=text,
                            page=page_number,
                            bbox=bbox,
                            confidence=self.default_confidence,
                            page_width=page_width,
                            page_height=page_height,
                        )
                    )
        return page_blocks

    @staticmethod
    def _rect_to_xywh(x0: float, y0: float, x1: float, y1: float) -> list[float]:
        """Convert PyMuPDF ``(x0, y0, x1, y1)`` coordinates to ``[x, y, w, h]``."""
        x = round(max(0.0, float(x0)), 4)
        y = round(max(0.0, float(y0)), 4)
        width = round(max(0.0, float(x1) - float(x0)), 4)
        height = round(max(0.0, float(y1) - float(y0)), 4)
        return [x, y, width, height]


_DEFAULT_OCR_PROVIDER: OCRProvider = PyMuPDFOCRProvider()


def extract_ocr_blocks(
    file_bytes: bytes,
    filename: str,
    provider: Optional[OCRProvider] = None,
) -> list[OCRBlock]:
    """Extract ``OCRBlock`` entries using the given or default ``OCRProvider``.

    Args:
        file_bytes: Raw bytes of the uploaded PDF or image document.
        filename: Original filename (used for format detection and diagnostics).
        provider: Optional custom ``OCRProvider`` instance (such as Member 1's
            PaddleOCR/DocTR/EasyOCR adapter). Defaults to ``PyMuPDFOCRProvider``.

    Returns:
        List of ``OCRBlock`` instances with page geometry and confidence scores.
    """
    active_provider = provider if provider is not None else _DEFAULT_OCR_PROVIDER
    return active_provider.extract_blocks(file_bytes=file_bytes, filename=filename)


__all__ = [
    "IMAGE_EXTENSIONS",
    "OCRNotConfiguredError",
    "OCRProvider",
    "PyMuPDFOCRProvider",
    "extract_ocr_blocks",
]
