import csv
import json
import os
import xml.etree.ElementTree as ET
from pathlib import Path

import facturx
import pypdf
import pytest
from typer.testing import CliRunner

from ii_workflow.main import app
from ii_workflow.models import InvoiceData

runner = CliRunner()


def _create_dummy_pdf(path: Path) -> Path:
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=72 * 8.5, height=72 * 11)
    with open(path, "wb") as f:
        writer.write(f)
    return path


def _stroeck_invoice_dict(**overrides) -> dict:
    data = {
        "vendor_name": "Ströck Gastronomiebetr. GmbH",
        "purchase_category": "Lebensmittel",
        "invoice_number": "3233",
        "date": "2026-12-23",
        "total_invoice_amount_gross": 13.7,
        "total_invoice_amount_net": 12.9,
        "total_invoice_amount_tax": 0.8,
        "tip_amount": 0.0,
        "total_payment_amount_gross": 13.7,
        "vat_breakdown": [
            {"vat_rate": 10.0, "net_amount": 3.18, "tax_amount": 0.32},
            {"vat_rate": 4.9, "net_amount": 9.72, "tax_amount": 0.48},
        ],
        "currency": "EUR",
        "iban": None,
        "payment_method": "bar",
        "gdrive_link": "https://drive.google.com/file/d/stroeck/view",
        "vendor_vat_id": "ATU64563314",
        "customer_vat_id": None,
        "customer_name": None,
        "vendor_address_street": "Town Town",
        "vendor_address_zip": "1030",
        "vendor_address_city": "Wien",
        "vendor_address_country": "AT",
        "payment_reference": None,
    }
    data.update(overrides)
    return data


def test_schema_clean_resolves_vat_breakdown_ref():
    """clean_schema must inline $defs/$ref and produce a valid Gemini ARRAY schema with minItems >= 1."""
    from ii_workflow.ingest import clean_schema

    raw = InvoiceData.model_json_schema()
    cleaned = clean_schema(raw)

    schema_json = json.dumps(cleaned)
    assert "$defs" not in schema_json
    assert "$ref" not in schema_json

    props = cleaned["properties"]
    assert "vat_breakdown" in props
    # Old flat VAT fields must no longer be in the LLM schema
    assert "net_amount_20_percent_VAT" not in props
    assert "tax_amount_20_percent_VAT" not in props

    vat_prop = props["vat_breakdown"]
    assert vat_prop["type"] == "ARRAY"
    assert vat_prop.get("minItems") == 1
    assert vat_prop["items"]["type"] == "OBJECT"
    item_props = vat_prop["items"]["properties"]
    assert {"vat_rate", "net_amount", "tax_amount"}.issubset(item_props.keys())


def test_validate_stroeck_4_9_and_10_percent_vat_passes(tmp_path, mocker):
    """Ströck receipt with 10% (3.18 / 0.32) and 4.9% (9.72 / 0.48) passes all validation checks."""
    json_path = tmp_path / "Stroeck_20261223.json"
    json_path.write_text(json.dumps(_stroeck_invoice_dict()))

    validated_dir = tmp_path / "validated"
    mocker.patch.dict(
        os.environ,
        {"WORK_DIR": str(tmp_path), "INGEST_DIR": str(tmp_path), "VALIDATED_DIR": str(validated_dir)},
    )

    result = runner.invoke(app, ["validate", str(json_path)])
    assert result.exit_code == 0, result.output

    out_path = validated_dir / "Stroeck_20261223-validated.json"
    assert out_path.exists()
    saved = json.loads(out_path.read_text())
    assert len(saved["vat_breakdown"]) == 2
    rates = {item["vat_rate"]: item for item in saved["vat_breakdown"]}
    assert rates[10.0]["net_amount"] == 3.18
    assert rates[10.0]["tax_amount"] == 0.32
    assert rates[4.9]["net_amount"] == 9.72
    assert rates[4.9]["tax_amount"] == 0.48


def test_validate_arbitrary_vat_rate_inconsistency_fails_code_3(tmp_path, mocker):
    """Inconsistent 4.9% (or 19%) VAT calculation fails validation with exit code 3."""
    bad = _stroeck_invoice_dict(
        vat_breakdown=[
            {"vat_rate": 10.0, "net_amount": 3.18, "tax_amount": 0.32},
            {"vat_rate": 4.9, "net_amount": 9.72, "tax_amount": 0.90},  # expected ~0.48
        ],
        total_invoice_amount_tax=1.22,
        total_invoice_amount_gross=14.12,
    )
    json_path = tmp_path / "bad_4_9.json"
    json_path.write_text(json.dumps(bad))

    validated_dir = tmp_path / "validated"
    mocker.patch.dict(
        os.environ,
        {"WORK_DIR": str(tmp_path), "INGEST_DIR": str(tmp_path), "VALIDATED_DIR": str(validated_dir)},
    )

    result = runner.invoke(app, ["validate", str(json_path)])
    assert result.exit_code == 3


def test_validate_empty_vat_breakdown_fails_code_3(tmp_path, mocker):
    """Empty vat_breakdown must fail validation with exit code 3."""
    bad = _stroeck_invoice_dict(
        vat_breakdown=[],
        total_invoice_amount_gross=0.0,
        total_invoice_amount_net=0.0,
        total_invoice_amount_tax=0.0,
    )
    json_path = tmp_path / "empty_vat.json"
    json_path.write_text(json.dumps(bad))

    validated_dir = tmp_path / "validated"
    mocker.patch.dict(
        os.environ,
        {"WORK_DIR": str(tmp_path), "INGEST_DIR": str(tmp_path), "VALIDATED_DIR": str(validated_dir)},
    )

    result = runner.invoke(app, ["validate", str(json_path)])
    assert result.exit_code == 3


def test_validate_tip_allocation_adds_zero_percent_vat_bucket(tmp_path, mocker):
    """Invoice with tip_amount > 0 appends a 0.0% VatBreakdownItem for the tip."""
    inv = _stroeck_invoice_dict(
        vendor_name="Jaipur Restaurant",
        total_invoice_amount_gross=120.0,
        total_invoice_amount_net=100.0,
        total_invoice_amount_tax=20.0,
        tip_amount=26.4,
        total_payment_amount_gross=146.4,
        vat_breakdown=[{"vat_rate": 20.0, "net_amount": 100.0, "tax_amount": 20.0}],
    )
    json_path = tmp_path / "jaipur.json"
    json_path.write_text(json.dumps(inv))

    validated_dir = tmp_path / "validated"
    mocker.patch.dict(
        os.environ,
        {"WORK_DIR": str(tmp_path), "INGEST_DIR": str(tmp_path), "VALIDATED_DIR": str(validated_dir)},
    )

    result = runner.invoke(app, ["validate", str(json_path)])
    assert result.exit_code == 0, result.output

    saved = json.loads((validated_dir / "jaipur-validated.json").read_text())
    zero_items = [b for b in saved["vat_breakdown"] if b["vat_rate"] == 0.0]
    assert len(zero_items) == 1
    assert zero_items[0]["net_amount"] == 26.4
    assert zero_items[0]["tax_amount"] == 0.0


def test_record_csv_projects_0_10_20_and_other_vat_columns(tmp_path, mocker):
    """CSV export populates 0%, 10%, 20% net columns and sums all other rates (4.9% + 13%) into net_amount_other_percent_VAT."""
    mocker.patch("ii_workflow.record.check_google_sheet_duplicate", return_value=False)

    validated_dir = tmp_path / "validated"
    validated_dir.mkdir()
    json_path = validated_dir / "multi_vat-validated.json"
    json_path.write_text(
        json.dumps(
            _stroeck_invoice_dict(
                total_invoice_amount_gross=153.7,
                total_invoice_amount_net=132.9,
                total_invoice_amount_tax=20.8,
                vat_breakdown=[
                    {"vat_rate": 0.0, "net_amount": 5.0, "tax_amount": 0.0},
                    {"vat_rate": 4.9, "net_amount": 9.72, "tax_amount": 0.48},
                    {"vat_rate": 10.0, "net_amount": 3.18, "tax_amount": 0.32},
                    {"vat_rate": 13.0, "net_amount": 15.0, "tax_amount": 1.95},
                    {"vat_rate": 20.0, "net_amount": 100.0, "tax_amount": 20.0},
                ],
            )
        )
    )

    result_csv = tmp_path / "invoices_record.csv"
    mocker.patch.dict(
        os.environ,
        {
            "VALIDATED_DIR": str(validated_dir),
            "RESULT_COLUMNS": (
                "vendor_name;invoice_number;date;"
                "net_amount_0_percent_VAT;net_amount_10_percent_VAT;"
                "net_amount_20_percent_VAT;net_amount_other_percent_VAT"
            ),
        },
    )

    res = runner.invoke(app, ["record", str(json_path), "--result_csv", str(result_csv)])
    assert res.exit_code == 0, res.output

    with open(result_csv, "r", newline="") as f:
        rows = list(csv.DictReader(f, delimiter=";"))
    assert len(rows) == 1
    row = rows[0]
    assert row["net_amount_0_percent_VAT"] == "5,00"
    assert row["net_amount_10_percent_VAT"] == "3,18"
    assert row["net_amount_20_percent_VAT"] == "100,00"
    # 4.9% (9.72) + 13% (15.00) = 24.72
    assert row["net_amount_other_percent_VAT"] == "24,72"


def test_zugferd_generates_valid_xml_for_4_9_and_10_percent_vat():
    """ZUGFeRD BASIC WL XML includes both 10% and 4.9% ApplicableTradeTax entries and passes XSD + Schematron."""
    from ii_workflow.record import generate_zugferd_xml

    invoice = InvoiceData.model_validate(_stroeck_invoice_dict())
    xml_bytes = generate_zugferd_xml(invoice)

    facturx.xml_check_xsd(xml_bytes, level="basicwl")
    facturx.xml_check_schematron(xml_bytes, level="basicwl")

    ns = {"ram": "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"}
    root = ET.fromstring(xml_bytes)
    tax_nodes = root.findall(".//ram:ApplicableTradeTax", ns)
    assert len(tax_nodes) == 2

    by_rate = {
        float(node.find("ram:RateApplicablePercent", ns).text): (
            node.find("ram:BasisAmount", ns).text,
            node.find("ram:CalculatedAmount", ns).text,
            node.find("ram:CategoryCode", ns).text,
        )
        for node in tax_nodes
    }
    assert by_rate[10.0] == ("3.18", "0.32", "S")
    assert by_rate[4.9] == ("9.72", "0.48", "S")
