"""FastAPI application exposing document classification and extraction endpoints."""

from __future__ import annotations

from fastapi import FastAPI, File, HTTPException, UploadFile

from app.extraction.pipeline import extract_document
from app.ocr.adapter import OCRNotConfiguredError, extract_ocr_blocks
from app.schemas.extraction import ExtractFromBlocksRequest, ExtractionResponse

app = FastAPI(
    title="Autonomous 3-Way Invoice Reconciliation - AI Service",
    version="0.1.0",
    description=(
        "Classifies procurement and settlement documents (PO, GRN, Supplier Invoice, "
        "Bank Transfer Slip) and extracts structured header fields and line items with "
        "page-level bounding box provenance."
    ),
)


@app.get("/health")
def health_check() -> dict[str, str]:
    """Return service liveness metadata."""
    return {"status": "ok", "service": "ai-service"}


@app.post("/extract/from-blocks", response_model=ExtractionResponse)
def extract_from_blocks(payload: ExtractFromBlocksRequest) -> ExtractionResponse:
    """Run document classification and field extraction on pre-computed OCR blocks."""
    return extract_document(payload.blocks)


@app.post("/extract", response_model=ExtractionResponse)
async def extract_from_file(file: UploadFile = File(...)) -> ExtractionResponse:
    """Extract OCR blocks from an uploaded PDF/image file and run the extraction pipeline."""
    file_bytes = await file.read()
    filename = file.filename or "document"

    if not file_bytes:
        raise HTTPException(
            status_code=422,
            detail=f"Uploaded file '{filename}' is empty.",
        )

    try:
        blocks = extract_ocr_blocks(file_bytes=file_bytes, filename=filename)
    except (OCRNotConfiguredError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return extract_document(blocks)


__all__ = ["app"]
