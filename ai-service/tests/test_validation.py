"""Tests for deterministic rule-based extraction validation."""

from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional

import pytest

from app.validation import (
    ValidationCode,
    ValidationConfig,
    ValidationStatus,
    merge_review_flags,
    validate_extraction,
)


def _field(value: Any, confidence: float = 0.95) -> dict[str, Any]:
    return {"value": value, "raw_text": None if value is None else str(value), "confidence": confidence}


def _valid_invoice_payload() -> dict[str, Any]:
    return {
        "document_type": "SUPPLIER_INVOICE",
        "document_type_confidence": 0.96,
        "headers": {
            "document_number": _field("INV-1001"),
            "document_date": _field("2026-12-10"),
            "due_date": _field("2026-12-30"),
            "currency": _field("LKR"),
            "subtotal": _field(16000.0),
            "tax_amount": _field(2880.0),
            "discount_amount": _field(500.0),
            "additional_charges": _field(120.0),
            "grand_total": _field(18500.0),
        },
        "line_items": [
            {
                "row_index": 1,
                "description": _field("Keyboard"),
                "quantity": _field(2),
                "unit_price": _field(5000.0),
                "line_total": _field(10000.0),
                "row_confidence": 0.95,
            },
            {
                "row_index": 2,
                "description": _field("Mouse"),
                "quantity": _field(3),
                "unit_price": _field(2000.0),
                "line_total": _field(6000.0),
                "row_confidence": 0.95,
            },
        ],
        "overall_confidence": 0.95,
        "needs_review": False,
        "review_reasons": [],
        "raw_text": "sample",
    }


def test_valid_supplier_invoice_passes() -> None:
    report = validate_extraction(_valid_invoice_payload())
    assert report.status == ValidationStatus.VALID
    assert report.is_valid is True
    assert report.needs_review is False
    assert report.issues == []
    assert report.review_reasons == []


def test_supports_attribute_objects_like_pydantic_models() -> None:
    class DocType(str, Enum):
        SUPPLIER_INVOICE = "SUPPLIER_INVOICE"

    @dataclass
    class FieldObj:
        value: Any

    @dataclass
    class LineObj:
        row_index: int
        quantity: FieldObj
        unit_price: FieldObj
        line_total: FieldObj

    @dataclass
    class HeadersObj:
        document_number: FieldObj
        document_date: FieldObj
        due_date: Optional[FieldObj]
        delivery_date: Optional[FieldObj]
        currency: FieldObj
        subtotal: FieldObj
        tax_amount: FieldObj
        discount_amount: FieldObj
        additional_charges: FieldObj
        grand_total: FieldObj

    @dataclass
    class ResponseObj:
        document_type: DocType
        headers: HeadersObj
        line_items: list[LineObj]

    model = ResponseObj(
        document_type=DocType.SUPPLIER_INVOICE,
        headers=HeadersObj(
            document_number=FieldObj("INV-200"),
            document_date=FieldObj("2026-12-01"),
            due_date=FieldObj("2026-12-15"),
            delivery_date=None,
            currency=FieldObj("USD"),
            subtotal=FieldObj(100.0),
            tax_amount=FieldObj(10.0),
            discount_amount=FieldObj(0.0),
            additional_charges=FieldObj(0.0),
            grand_total=FieldObj(110.0),
        ),
        line_items=[
            LineObj(
                row_index=1,
                quantity=FieldObj(4),
                unit_price=FieldObj(25.0),
                line_total=FieldObj(100.0),
            )
        ],
    )

    report = validate_extraction(model)
    assert report.status == ValidationStatus.VALID
    assert report.document_type == "SUPPLIER_INVOICE"


def test_rounding_tolerance_allows_small_diff_and_rejects_large_diff() -> None:
    payload = _valid_invoice_payload()
    payload["line_items"] = [
        {
            "row_index": 1,
            "quantity": _field(3),
            "unit_price": _field(33.33),
            "line_total": _field(100.01),
        }
    ]
    payload["headers"]["subtotal"] = _field(100.01)
    payload["headers"]["tax_amount"] = _field(0.0)
    payload["headers"]["discount_amount"] = _field(0.0)
    payload["headers"]["additional_charges"] = _field(0.0)
    payload["headers"]["grand_total"] = _field(100.01)

    report = validate_extraction(payload)
    assert report.status == ValidationStatus.VALID

    payload["line_items"][0]["line_total"] = _field(100.05)
    payload["headers"]["subtotal"] = _field(100.05)
    payload["headers"]["grand_total"] = _field(100.05)
    failed = validate_extraction(payload)
    assert failed.status == ValidationStatus.INVALID
    assert any(issue.code == ValidationCode.LINE_TOTAL_MISMATCH for issue in failed.issues)


def test_detects_line_subtotal_and_grand_total_mismatches() -> None:
    payload = _valid_invoice_payload()
    payload["line_items"][0]["line_total"] = _field(15000.0)
    payload["headers"]["subtotal"] = _field(20000.0)
    payload["headers"]["grand_total"] = _field(25000.0)

    report = validate_extraction(payload)
    codes = {issue.code for issue in report.issues}
    assert report.status == ValidationStatus.INVALID
    assert ValidationCode.LINE_TOTAL_MISMATCH in codes
    assert ValidationCode.SUBTOTAL_MISMATCH in codes
    assert ValidationCode.GRAND_TOTAL_MISMATCH in codes


def test_detects_negative_values() -> None:
    payload = _valid_invoice_payload()
    payload["line_items"][0]["quantity"] = _field(-2)
    payload["headers"]["tax_amount"] = _field(-100.0)

    report = validate_extraction(payload)
    negatives = [issue for issue in report.issues if issue.code == ValidationCode.NEGATIVE_VALUE]
    assert report.status == ValidationStatus.INVALID
    assert len(negatives) == 2


def test_currency_validation_rules() -> None:
    payload = _valid_invoice_payload()
    payload["headers"]["currency"] = _field("LKR123")
    invalid = validate_extraction(payload)
    assert invalid.status == ValidationStatus.INVALID
    assert invalid.issues[0].code == ValidationCode.INVALID_CURRENCY

    payload["headers"]["currency"] = _field("JPY")
    strict = validate_extraction(
        payload,
        ValidationConfig(allowed_currencies=frozenset({"LKR", "USD"})),
    )
    assert strict.status == ValidationStatus.INVALID
    assert strict.issues[0].code == ValidationCode.INVALID_CURRENCY


def test_date_ordering_and_format_validation() -> None:
    payload = _valid_invoice_payload()
    payload["headers"]["document_date"] = _field("2026-12-30")
    payload["headers"]["due_date"] = _field("2026-12-01")
    payload["headers"]["delivery_date"] = _field("2026-12-05")

    report = validate_extraction(payload)
    date_order_issues = [i for i in report.issues if i.code == ValidationCode.INVALID_DATE_ORDER]
    assert report.status == ValidationStatus.INVALID
    assert len(date_order_issues) == 2

    payload_bad_fmt = _valid_invoice_payload()
    payload_bad_fmt["headers"]["due_date"] = _field("30-12-2026")
    bad_fmt_report = validate_extraction(payload_bad_fmt)
    assert bad_fmt_report.status == ValidationStatus.INVALID
    assert bad_fmt_report.issues[0].code == ValidationCode.INVALID_DATE_FORMAT


def test_missing_fields_flag_needs_review_without_guessing() -> None:
    payload = _valid_invoice_payload()
    payload["line_items"][0]["unit_price"] = _field(None)

    report = validate_extraction(payload)
    assert report.status == ValidationStatus.NEEDS_REVIEW
    assert report.is_valid is False
    assert report.needs_review is True
    assert any(issue.code == ValidationCode.MISSING_REQUIRED_FIELD for issue in report.issues)

    unknown_report = validate_extraction({"document_type": "UNKNOWN", "headers": {}, "line_items": []})
    assert unknown_report.status == ValidationStatus.NEEDS_REVIEW
    assert unknown_report.issues[0].code == ValidationCode.UNKNOWN_DOCUMENT_TYPE


def test_bank_transfer_slip_and_grn_rules() -> None:
    bank_slip = {
        "document_type": "BANK_TRANSFER_SLIP",
        "headers": {
            "transfer_reference": _field("TXN-88412"),
            "transfer_date": _field("2026-12-10"),
            "currency": _field("LKR"),
            "transfer_amount": _field(18500.0),
        },
        "line_items": [],
    }
    bank_report = validate_extraction(bank_slip)
    assert bank_report.status == ValidationStatus.VALID

    bank_slip["headers"]["transfer_amount"] = _field(0.0)
    zero_bank = validate_extraction(bank_slip)
    assert zero_bank.status == ValidationStatus.INVALID
    assert zero_bank.issues[0].code == ValidationCode.NON_POSITIVE_AMOUNT

    grn = {
        "document_type": "GOODS_RECEIVED_NOTE",
        "headers": {
            "document_number": _field("GRN-501"),
            "document_date": _field("2026-12-09"),
            "delivery_date": _field("2026-12-10"),
        },
        "line_items": [
            {"row_index": 1, "description": _field("Keyboard"), "quantity": _field(2)},
        ],
    }
    grn_report = validate_extraction(grn)
    assert grn_report.status == ValidationStatus.VALID


def test_merge_review_flags_deduplicates_reasons() -> None:
    payload = _valid_invoice_payload()
    payload["headers"]["currency"] = _field("LKR123")
    report = validate_extraction(payload)
    assert len(report.review_reasons) == 1
    needs_review, reasons = merge_review_flags(
        True,
        ["Low confidence on supplier_name", report.review_reasons[0]],
        report,
    )
    assert needs_review is True
    assert reasons == [
        "Low confidence on supplier_name",
        report.review_reasons[0],
    ]


def test_negative_tolerance_raises_value_error() -> None:
    with pytest.raises(ValueError):
        validate_extraction(_valid_invoice_payload(), ValidationConfig(tolerance=-0.01))
