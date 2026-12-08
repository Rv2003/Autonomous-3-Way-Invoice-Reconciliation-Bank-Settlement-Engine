"""End-to-end FastAPI tests for document extraction, OCR fallback, and bounding-box provenance."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import fitz
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.schemas.extraction import DocumentType, ExtractionResponse

TESTS_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = TESTS_DIR / "fixtures"
REPO_ROOT = TESTS_DIR.parent.parent
CONTRACT_EXAMPLE_PATH = REPO_ROOT / "docs" / "extract_contract_example.json"

client = TestClient(app)


def _load_fixture(filename: str) -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / filename).read_text(encoding="utf-8"))


def _assert_valid_source_dict(source: Any, label: str) -> None:
    """Assert strict A3WIRBSE-38 coordinate provenance on a serialized SourceLocation."""
    assert isinstance(source, dict), f"{label} is missing source provenance"
    page = source.get("page")
    assert isinstance(page, int) and page >= 1, f"{label} has invalid page: {page!r}"

    bbox = source.get("bbox")
    assert isinstance(bbox, list) and len(bbox) == 4, f"{label} bbox must have 4 numbers: {bbox!r}"
    x, y, w, h = bbox
    assert x >= 0.0 and y >= 0.0, f"{label} bbox origin must be non-negative: {bbox!r}"
    assert w > 0.0 and h > 0.0, f"{label} bbox width and height must be positive: {bbox!r}"

    norm_bbox = source.get("normalized_bbox")
    assert isinstance(norm_bbox, list) and len(norm_bbox) == 4, (
        f"{label} normalized_bbox must have 4 numbers: {norm_bbox!r}"
    )
    for idx, coord in enumerate(norm_bbox):
        assert 0.0 <= coord <= 1.0, (
            f"{label} normalized_bbox[{idx}]={coord} out of [0, 1]: {norm_bbox!r}"
        )


def _assert_response_provenance(payload: dict[str, Any]) -> ExtractionResponse:
    """Validate response schema and verify A3WIRBSE-38 coordinates on every non-null field/item."""
    parsed = ExtractionResponse.model_validate(payload)

    headers = payload["headers"]
    assert isinstance(headers, dict)
    for field_name, field_obj in headers.items():
        if field_obj is None:
            continue
        assert field_obj["value"] is not None, f"headers.{field_name} has null value"
        assert 0.0 <= field_obj["confidence"] <= 1.0, f"headers.{field_name} confidence out of range"
        _assert_valid_source_dict(field_obj.get("source"), f"headers.{field_name}")

    for idx, item in enumerate(payload["line_items"]):
        assert 0.0 <= item["row_confidence"] <= 1.0
        _assert_valid_source_dict(item.get("source"), f"line_items[{idx}]")
        for cell_name in (
            "description",
            "product_ref",
            "unit",
            "quantity",
            "unit_price",
            "line_total",
        ):
            cell = item.get(cell_name)
            if cell is None:
                continue
            assert cell["value"] is not None, f"line_items[{idx}].{cell_name} has null value"
            assert 0.0 <= cell["confidence"] <= 1.0
            _assert_valid_source_dict(cell.get("source"), f"line_items[{idx}].{cell_name}")

    return parsed


def _build_digital_invoice_pdf_bytes() -> bytes:
    """Create an in-memory digital PDF invoice with PyMuPDF for real upload testing."""
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)

    # Title banner (top 25%)
    page.insert_text((220, 56), "TAX INVOICE", fontsize=18)

    # Supplier & header metadata
    page.insert_text((50, 96), "Supplier:", fontsize=11)
    page.insert_text((150, 96), "Acme Hardware Ltd", fontsize=11)
    page.insert_text((50, 116), "Tax ID:", fontsize=11)
    page.insert_text((150, 116), "US-94-3829104", fontsize=11)
    page.insert_text((50, 146), "Invoice No:", fontsize=11)
    page.insert_text((150, 146), "INV-9921", fontsize=11)
    page.insert_text((50, 166), "PO Reference:", fontsize=11)
    page.insert_text((150, 166), "PO-1001", fontsize=11)
    page.insert_text((50, 186), "Issue Date:", fontsize=11)
    page.insert_text((150, 186), "2026-11-10", fontsize=11)
    page.insert_text((50, 206), "Due Date:", fontsize=11)
    page.insert_text((150, 206), "2026-12-10", fontsize=11)
    page.insert_text((50, 226), "Currency:", fontsize=11)
    page.insert_text((150, 226), "USD", fontsize=11)

    # Line-item table header
    page.insert_text((50, 280), "SKU", fontsize=11)
    page.insert_text((120, 280), "Description", fontsize=11)
    page.insert_text((280, 280), "Unit", fontsize=11)
    page.insert_text((345, 280), "Qty", fontsize=11)
    page.insert_text((415, 280), "Unit Price", fontsize=11)
    page.insert_text((500, 280), "Line Total", fontsize=11)

    # Line-item row 1
    page.insert_text((50, 306), "LAP-01", fontsize=11)
    page.insert_text((120, 306), "Laptops", fontsize=11)
    page.insert_text((280, 306), "pcs", fontsize=11)
    page.insert_text((345, 306), "50", fontsize=11)
    page.insert_text((415, 306), "$1,050.00", fontsize=11)
    page.insert_text((500, 306), "$52,500.00", fontsize=11)

    # Financial summary
    page.insert_text((380, 370), "Subtotal:", fontsize=11)
    page.insert_text((500, 370), "$52,500.00", fontsize=11)
    page.insert_text((380, 392), "Tax:", fontsize=11)
    page.insert_text((500, 392), "$2,625.00", fontsize=11)
    page.insert_text((380, 416), "Grand Total:", fontsize=11)
    page.insert_text((500, 416), "$55,125.00", fontsize=11)

    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def _build_blank_pdf_bytes() -> bytes:
    """Create an in-memory PDF with no embedded text layer (simulating a scanned PDF)."""
    doc = fitz.open()
    doc.new_page(width=612, height=792)
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def test_health_endpoint() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "ai-service"}


def test_extract_from_blocks_purchase_order_fixture() -> None:
    fixture = _load_fixture("sample_po_ocr.json")
    response = client.post("/extract/from-blocks", json=fixture)

    assert response.status_code == 200
    data = response.json()
    parsed = _assert_response_provenance(data)

    assert parsed.document_type == DocumentType.PURCHASE_ORDER
    assert parsed.document_type_confidence >= 0.80
    assert parsed.needs_review is False
    assert parsed.review_reasons == []

    headers = parsed.headers
    assert headers.document_number is not None and headers.document_number.value == "PO-1001"
    assert headers.supplier_name is not None and headers.supplier_name.value == "Acme Hardware Ltd"
    assert headers.supplier_tax_id is not None and headers.supplier_tax_id.value == "US-94-3829104"
    assert headers.document_date is not None and headers.document_date.value == "2026-11-01"
    assert headers.delivery_date is not None and headers.delivery_date.value == "2026-11-08"
    assert headers.currency is not None and headers.currency.value == "USD"
    assert headers.subtotal is not None and headers.subtotal.value == pytest.approx(50000.0)
    assert headers.grand_total is not None and headers.grand_total.value == pytest.approx(50000.0)

    assert len(parsed.line_items) == 1
    item = parsed.line_items[0]
    assert item.product_ref is not None and item.product_ref.value == "LAP-01"
    assert item.description is not None and item.description.value == "Laptops"
    assert item.unit is not None and item.unit.value == "pcs"
    assert item.quantity is not None and item.quantity.value == pytest.approx(50.0)
    assert item.unit_price is not None and item.unit_price.value == pytest.approx(1000.0)
    assert item.line_total is not None and item.line_total.value == pytest.approx(50000.0)


def test_extract_from_blocks_grn_fixture() -> None:
    fixture = _load_fixture("sample_grn_ocr.json")
    response = client.post("/extract/from-blocks", json=fixture)

    assert response.status_code == 200
    data = response.json()
    parsed = _assert_response_provenance(data)

    assert parsed.document_type == DocumentType.GOODS_RECEIVED_NOTE
    assert parsed.document_type_confidence >= 0.85
    assert parsed.needs_review is False
    assert parsed.review_reasons == []

    headers = parsed.headers
    assert headers.document_number is not None and headers.document_number.value == "GRN-502"
    assert headers.po_reference is not None and headers.po_reference.value == "PO-1001"
    assert headers.supplier_name is not None and headers.supplier_name.value == "Acme Hardware Ltd"
    assert headers.delivery_date is not None and headers.delivery_date.value == "2026-11-08"

    assert len(parsed.line_items) == 1
    item = parsed.line_items[0]
    assert item.product_ref is not None and item.product_ref.value == "LAP-01"
    assert item.description is not None and item.description.value == "Laptops"
    assert item.unit is not None and item.unit.value == "pcs"
    assert item.quantity is not None and item.quantity.value == pytest.approx(50.0)
    assert item.unit_price is None
    assert item.line_total is None


def test_extract_from_blocks_supplier_invoice_fixture() -> None:
    fixture = _load_fixture("sample_invoice_ocr.json")
    response = client.post("/extract/from-blocks", json=fixture)

    assert response.status_code == 200
    data = response.json()
    parsed = _assert_response_provenance(data)

    assert parsed.document_type == DocumentType.SUPPLIER_INVOICE
    assert parsed.document_type_confidence >= 0.85
    assert parsed.needs_review is False
    assert parsed.review_reasons == []

    headers = parsed.headers
    assert headers.document_number is not None and headers.document_number.value == "INV-9921"
    assert headers.po_reference is not None and headers.po_reference.value == "PO-1001"
    assert headers.supplier_name is not None and headers.supplier_name.value == "Acme Hardware Ltd"
    assert headers.document_date is not None and headers.document_date.value == "2026-11-10"
    assert headers.due_date is not None and headers.due_date.value == "2026-12-10"
    assert headers.currency is not None and headers.currency.value == "USD"
    assert headers.subtotal is not None and headers.subtotal.value == pytest.approx(52500.0)
    assert headers.tax_amount is not None and headers.tax_amount.value == pytest.approx(2625.0)
    assert headers.grand_total is not None and headers.grand_total.value == pytest.approx(55125.0)

    assert len(parsed.line_items) == 1
    item = parsed.line_items[0]
    assert item.product_ref is not None and item.product_ref.value == "LAP-01"
    assert item.description is not None and item.description.value == "Laptops"
    assert item.unit is not None and item.unit.value == "pcs"
    assert item.quantity is not None and item.quantity.value == pytest.approx(50.0)
    assert item.unit_price is not None and item.unit_price.value == pytest.approx(1050.0)
    assert item.line_total is not None and item.line_total.value == pytest.approx(52500.0)


def test_extract_from_blocks_bank_transfer_slip_fixture() -> None:
    fixture = _load_fixture("sample_bank_slip_ocr.json")
    response = client.post("/extract/from-blocks", json=fixture)

    assert response.status_code == 200
    data = response.json()
    parsed = _assert_response_provenance(data)

    assert parsed.document_type == DocumentType.BANK_TRANSFER_SLIP
    assert parsed.document_type_confidence >= 0.85
    assert parsed.needs_review is False
    assert parsed.review_reasons == []

    headers = parsed.headers
    assert headers.document_number is not None and headers.document_number.value == "BTS-7781"
    assert (
        headers.transfer_reference is not None
        and headers.transfer_reference.value == "UTR-20261115-0091"
    )
    assert headers.transfer_date is not None and headers.transfer_date.value == "2026-11-15"
    assert (
        headers.beneficiary_name is not None
        and headers.beneficiary_name.value == "Acme Hardware Ltd"
    )
    assert headers.bank_name is not None and headers.bank_name.value == "Commercial Bank"
    assert headers.account_number is not None and headers.account_number.value == "1002345678"
    assert headers.currency is not None and headers.currency.value == "USD"
    assert (
        headers.transfer_amount is not None
        and headers.transfer_amount.value == pytest.approx(55125.0)
    )
    assert parsed.line_items == []


def test_extract_digital_pdf_upload_end_to_end() -> None:
    pdf_bytes = _build_digital_invoice_pdf_bytes()
    response = client.post(
        "/extract",
        files={"file": ("sample_invoice.pdf", pdf_bytes, "application/pdf")},
    )

    assert response.status_code == 200
    data = response.json()
    parsed = _assert_response_provenance(data)

    assert parsed.document_type == DocumentType.SUPPLIER_INVOICE
    assert parsed.document_type_confidence >= 0.80
    assert parsed.headers.document_number is not None
    assert parsed.headers.document_number.value == "INV-9921"
    assert parsed.headers.po_reference is not None
    assert parsed.headers.po_reference.value == "PO-1001"
    assert parsed.headers.subtotal is not None
    assert parsed.headers.subtotal.value == pytest.approx(52500.0)
    assert parsed.headers.tax_amount is not None
    assert parsed.headers.tax_amount.value == pytest.approx(2625.0)
    assert parsed.headers.grand_total is not None
    assert parsed.headers.grand_total.value == pytest.approx(55125.0)

    assert len(parsed.line_items) == 1
    item = parsed.line_items[0]
    assert item.description is not None and "Laptops" in str(item.description.value)
    assert item.quantity is not None and item.quantity.value == pytest.approx(50.0)
    assert item.unit_price is not None and item.unit_price.value == pytest.approx(1050.0)
    assert item.line_total is not None and item.line_total.value == pytest.approx(52500.0)
    assert "TAX INVOICE" in parsed.raw_text


def test_extract_empty_file_returns_422() -> None:
    response = client.post(
        "/extract",
        files={"file": ("empty.pdf", b"", "application/pdf")},
    )
    assert response.status_code == 422
    detail = response.json().get("detail", "")
    assert "empty" in detail.lower()


def test_extract_image_upload_returns_422_with_ocr_detail() -> None:
    fake_png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    response = client.post(
        "/extract",
        files={"file": ("invoice_scan.png", fake_png_bytes, "image/png")},
    )
    assert response.status_code == 422
    detail = response.json().get("detail", "")
    assert "ocr" in detail.lower() or "image" in detail.lower()


def test_extract_scanned_textless_pdf_returns_422() -> None:
    blank_pdf = _build_blank_pdf_bytes()
    response = client.post(
        "/extract",
        files={"file": ("scanned_invoice.pdf", blank_pdf, "application/pdf")},
    )
    assert response.status_code == 422
    detail = response.json().get("detail", "")
    assert "ocr" in detail.lower() or "text layer" in detail.lower()


def test_review_flag_on_empty_blocks() -> None:
    response = client.post("/extract/from-blocks", json={"blocks": []})
    assert response.status_code == 200
    parsed = ExtractionResponse.model_validate(response.json())

    assert parsed.document_type == DocumentType.UNKNOWN
    assert parsed.needs_review is True
    assert len(parsed.review_reasons) > 0
    assert parsed.line_items == []


def test_review_flag_on_unknown_document() -> None:
    payload = {
        "blocks": [
            {
                "text": "Company Holiday Schedule 2026",
                "page": 1,
                "bbox": [50.0, 40.0, 250.0, 18.0],
                "confidence": 0.98,
                "page_width": 612.0,
                "page_height": 792.0,
            },
            {
                "text": "All offices will remain closed on Friday for annual maintenance.",
                "page": 1,
                "bbox": [50.0, 90.0, 380.0, 14.0],
                "confidence": 0.97,
                "page_width": 612.0,
                "page_height": 792.0,
            },
        ]
    }
    response = client.post("/extract/from-blocks", json=payload)
    assert response.status_code == 200
    parsed = _assert_response_provenance(response.json())

    assert parsed.document_type == DocumentType.UNKNOWN
    assert parsed.needs_review is True
    assert len(parsed.review_reasons) > 0


def test_review_flag_on_low_confidence_blocks() -> None:
    fixture = _load_fixture("sample_invoice_ocr.json")
    for block in fixture["blocks"]:
        block["confidence"] = 0.45

    response = client.post("/extract/from-blocks", json=fixture)
    assert response.status_code == 200
    parsed = _assert_response_provenance(response.json())

    assert parsed.document_type == DocumentType.SUPPLIER_INVOICE
    assert parsed.overall_confidence < 0.75
    assert parsed.needs_review is True
    assert len(parsed.review_reasons) > 0
    assert any("low" in reason.lower() for reason in parsed.review_reasons)


def test_docs_contract_example_matches_schema() -> None:
    assert CONTRACT_EXAMPLE_PATH.is_file(), f"Missing contract example: {CONTRACT_EXAMPLE_PATH}"
    example_payload = json.loads(CONTRACT_EXAMPLE_PATH.read_text(encoding="utf-8"))
    parsed = _assert_response_provenance(example_payload)
    assert parsed.document_type == DocumentType.SUPPLIER_INVOICE
    assert len(parsed.line_items) == 2
