# AI Service (Document Classification & Structured Extraction)

FastAPI microservice that classifies procurement and settlement documents (`PURCHASE_ORDER`, `GOODS_RECEIVED_NOTE`, `SUPPLIER_INVOICE`, `BANK_TRANSFER_SLIP`, `UNKNOWN`) and extracts header fields, line items, confidence scores, review flags, and page/bounding-box provenance (`SourceLocation`).

## Prerequisites

- Python 3.11 or later (tested on Python 3.13)
- `pip`

## Setup

Create a virtual environment inside `ai-service/` and install dependencies from `requirements.txt`.

### Bash / WSL

```bash
cd ai-service
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### PowerShell (Windows)

```powershell
cd ai-service
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Run the service

Start the FastAPI development server on port `8001` from inside `ai-service/`:

```bash
uvicorn app.main:app --reload --port 8001
```

Interactive OpenAPI docs are available at <http://localhost:8001/docs>.

## Run tests

From inside `ai-service/` with the virtual environment activated:

```bash
pytest
```

Sample OCR fixtures for all 4 document types live in `ai-service/tests/fixtures/`:
- `sample_po_ocr.json`
- `sample_grn_ocr.json`
- `sample_invoice_ocr.json`
- `sample_bank_slip_ocr.json`

## API Endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Service health check returning `{"status": "ok", "service": "ai-service"}` |
| `POST` | `/extract/from-blocks` | Classifies and extracts fields directly from pre-computed `OCRBlock` JSON (`ExtractFromBlocksRequest`) |
| `POST` | `/extract` | Accepts a multipart `file` upload (digital PDF out of the box via PyMuPDF; images/scanned PDFs via pluggable `OCRProvider`) |

### Error behavior on `POST /extract`

Returns HTTP `422 Unprocessable Entity` with a descriptive `detail` message when:
- The uploaded file is empty.
- The file format is unsupported or unreadable as PDF.
- A scanned (image-only) PDF or image file (`.png`, `.jpg`, `.jpeg`, etc.) is uploaded before a pretrained OCR engine is registered.

## Shared JSON Contract

The response schema is defined in [`app/schemas/extraction.py`](app/schemas/extraction.py) (`ExtractionResponse`) with a complete example payload at [`../docs/extract_contract_example.json`](../docs/extract_contract_example.json).

Every extracted header field and line-item cell includes:
- `value`: normalized value (ISO `YYYY-MM-DD` dates, 3-letter ISO currency codes, `float` amounts/quantities, or cleaned text)
- `raw_text`: original matched OCR text
- `confidence`: score in `[0.0, 1.0]`
- `source`: `{"page": 1, "bbox": [x, y, width, height], "normalized_bbox": [nx, ny, nw, nh]}` for interactive bounding-box highlighting in the UI

Top-level responses also include `overall_confidence`, `needs_review`, `review_reasons`, and reading-order `raw_text`.

## Plugging in a Pretrained OCR Engine (Member 1 Integration)

The OCR boundary lives in [`app/ocr/adapter.py`](app/ocr/adapter.py). Digital PDFs use `PyMuPDFOCRProvider` by default. To plug in PaddleOCR, DocTR, EasyOCR, or another OCR engine for scanned PDFs and images without modifying the extraction pipeline:

1. Implement the `OCRProvider` protocol:

```python
from app.ocr.adapter import OCRProvider
from app.schemas.extraction import OCRBlock


class CustomOCRProvider:
    def extract_blocks(self, file_bytes: bytes, filename: str) -> list[OCRBlock]:
        # Run OCR engine and return positioned OCRBlock entries
        ...
```

2. Pass the provider into `extract_ocr_blocks(file_bytes, filename, provider=CustomOCRProvider())` or replace `_DEFAULT_OCR_PROVIDER` in `app/ocr/adapter.py`.
