import csv
import json
import os
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import Mock

import facturx
import openpyxl
import pypdf
import pytest
import typer
from loguru import logger
from typer.testing import CliRunner

from ii_workflow.main import app
from ii_workflow.models import InvoiceData

runner = CliRunner()


@pytest.fixture
def caplog_loguru(caplog):
    """Route loguru messages into pytest's caplog."""
    handler_id = logger.add(caplog.handler, format="{level}: {message}")
    yield caplog
    logger.remove(handler_id)


def _create_dummy_pdf(path: Path) -> Path:
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=72 * 8.5, height=72 * 11)
    with open(path, "wb") as f:
        writer.write(f)
    return path


def _base_invoice_dict(**overrides) -> dict:
    data = {
        "vendor_name": "Test Vendor GmbH",
        "purchase_category": "Büromaterial",
        "invoice_number": "INV-100",
        "date": "2026-12-23",
        "total_invoice_amount_gross": 120.0,
        "total_invoice_amount_net": 100.0,
        "total_invoice_amount_tax": 20.0,
        "tip_amount": 0.0,
        "total_payment_amount_gross": 120.0,
        "tax_amount_0_percent_VAT": 0.0,
        "tax_amount_10_percent_VAT": 0.0,
        "tax_amount_13_percent_VAT": 0.0,
        "tax_amount_20_percent_VAT": 20.0,
        "net_amount_0_percent_VAT": 0.0,
        "net_amount_10_percent_VAT": 0.0,
        "net_amount_13_percent_VAT": 0.0,
        "net_amount_20_percent_VAT": 100.0,
        "currency": "EUR",
        "iban": "AT123456789012345678",
        "payment_method": "Bankkonto",
        "vendor_vat_id": "ATU68822002",
        "customer_vat_id": "ATU77016578",
        "customer_name": "SpiralUp! GmbH",
        "vendor_address_street": "Spengergasse 20",
        "vendor_address_zip": "1050",
        "vendor_address_city": "Wien",
        "vendor_address_country": "AT",
        "payment_reference": None,
        "gdrive_link": "https://drive.google.com/file/d/123/view",
    }
    data.update(overrides)
    return data


# =============================================================================
# Phase 1: ZUGFeRD Robustness, Atomic Recording & Local CSV Duplicate Check
# =============================================================================


def test_zugferd_missing_vendor_vat_uses_synthetic_seller_id():
    """Missing vendor_vat_id must emit a synthetic BT-29 <ram:ID> and pass XSD + Schematron."""
    from ii_workflow.record import generate_zugferd_xml

    invoice = InvoiceData.model_validate(
        _base_invoice_dict(
            vendor_name="Neunerhaus – Hilfe für obdachlose Menschen",
            vendor_vat_id=None,
            total_invoice_amount_gross=2000.0,
            total_invoice_amount_net=2000.0,
            total_invoice_amount_tax=0.0,
            total_payment_amount_gross=None,
            tax_amount_20_percent_VAT=0.0,
            net_amount_20_percent_VAT=0.0,
            net_amount_0_percent_VAT=2000.0,
        )
    )

    xml_bytes = generate_zugferd_xml(invoice)
    facturx.xml_check_xsd(xml_bytes, level="basicwl")
    facturx.xml_check_schematron(xml_bytes, level="basicwl")

    root = ET.fromstring(xml_bytes)
    ns = {"ram": "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"}
    seller_id = root.find(".//ram:SellerTradeParty/ram:ID", ns)
    assert seller_id is not None
    assert seller_id.text and len(seller_id.text.strip()) > 0
    assert root.find(".//ram:SellerTradeParty/ram:SpecifiedTaxRegistration", ns) is None


def test_zugferd_malformed_vat_and_country_sanitized():
    """Dirty VAT prefixes, non-ISO tax IDs, and full country names are normalized so Schematron passes."""
    from ii_workflow.record import generate_zugferd_xml

    # Case A: Cleanable VAT ("UID: ATU 1234 5678") + full country name ("Österreich")
    inv_cleanable = InvoiceData.model_validate(
        _base_invoice_dict(
            vendor_vat_id="UID: ATU 1234 5678",
            vendor_address_country="Österreich",
        )
    )
    xml_a = generate_zugferd_xml(inv_cleanable)
    facturx.xml_check_xsd(xml_a, level="basicwl")
    facturx.xml_check_schematron(xml_a, level="basicwl")

    ns = {"ram": "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"}
    root_a = ET.fromstring(xml_a)
    assert root_a.find(".//ram:SellerTradeParty/ram:SpecifiedTaxRegistration/ram:ID", ns).text == "ATU12345678"
    assert root_a.find(".//ram:SellerTradeParty/ram:PostalTradeAddress/ram:CountryID", ns).text == "AT"

    # Case B: Uncleanable Steuernummer ("123/456/78901") -> falls back to synthetic Seller ID (BT-29)
    inv_invalid_vat = InvoiceData.model_validate(
        _base_invoice_dict(
            vendor_vat_id="123/456/78901",
            vendor_address_country="Deutschland",
        )
    )
    xml_b = generate_zugferd_xml(inv_invalid_vat)
    facturx.xml_check_xsd(xml_b, level="basicwl")
    facturx.xml_check_schematron(xml_b, level="basicwl")

    root_b = ET.fromstring(xml_b)
    assert root_b.find(".//ram:SellerTradeParty/ram:SpecifiedTaxRegistration", ns) is None
    assert root_b.find(".//ram:SellerTradeParty/ram:ID", ns) is not None
    assert root_b.find(".//ram:SellerTradeParty/ram:PostalTradeAddress/ram:CountryID", ns).text == "DE"


def test_zugferd_tip_option_a_consistent_totals():
    """Option A: When tip is allocated to 0% VAT, XML totals include the tip and match tax breakdown sums."""
    from ii_workflow.record import generate_zugferd_xml

    invoice = InvoiceData.model_validate(
        _base_invoice_dict(
            vendor_name="Jaipur Restaurant",
            vendor_vat_id=None,
            total_invoice_amount_gross=120.0,
            total_invoice_amount_net=100.0,
            total_invoice_amount_tax=20.0,
            tip_amount=26.4,
            total_payment_amount_gross=146.4,
            tax_amount_20_percent_VAT=20.0,
            net_amount_20_percent_VAT=100.0,
            net_amount_0_percent_VAT=26.4,
        )
    )

    xml_bytes = generate_zugferd_xml(invoice)
    facturx.xml_check_xsd(xml_bytes, level="basicwl")
    facturx.xml_check_schematron(xml_bytes, level="basicwl")

    ns = {"ram": "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"}
    root = ET.fromstring(xml_bytes)

    assert root.find(".//ram:LineTotalAmount", ns).text == "126.40"
    assert root.find(".//ram:TaxBasisTotalAmount", ns).text == "126.40"
    assert root.find(".//ram:TaxTotalAmount", ns).text == "20.00"
    assert root.find(".//ram:GrandTotalAmount", ns).text == "146.40"
    assert root.find(".//ram:DuePayableAmount", ns).text == "146.40"


def test_record_atomic_no_csv_row_on_zugferd_failure(tmp_path, mocker):
    """If ZUGFeRD generation fails, NO row may be written to invoices_record.csv and scan_file is preserved."""
    mocker.patch("ii_workflow.record.check_google_sheet_duplicate", return_value=False)
    mocker.patch("facturx.generate_from_file", side_effect=RuntimeError("Simulated Schematron failure"))

    validated_dir = tmp_path / "validated"
    validated_dir.mkdir()
    json_path = validated_dir / "inv-validated.json"
    json_path.write_text(json.dumps(_base_invoice_dict()))

    scan_path = _create_dummy_pdf(tmp_path / "inv.pdf")
    archive_dir = tmp_path / "archive"
    result_csv = tmp_path / "invoices_record.csv"

    mocker.patch.dict(
        os.environ,
        {
            "VALIDATED_DIR": str(validated_dir),
            "RESULT_COLUMNS": "vendor_name;invoice_number;date;total_invoice_amount_gross",
        },
    )

    result = runner.invoke(
        app,
        [
            "record",
            str(json_path),
            "--result_csv",
            str(result_csv),
            "--scan_file",
            str(scan_path),
            "--scan_archive_dir",
            str(archive_dir),
        ],
    )

    assert result.exit_code == 3
    assert scan_path.exists(), "Original scan file must be preserved on ZUGFeRD failure"
    assert not result_csv.exists(), "CSV must NOT be created/written when ZUGFeRD fails"


def test_record_local_csv_duplicate_check(tmp_path, mocker):
    """Local invoices_record.csv duplicate check prevents double-writing even if Google Sheets returns False."""
    mocker.patch("ii_workflow.record.check_google_sheet_duplicate", return_value=False)

    validated_dir = tmp_path / "validated"
    validated_dir.mkdir()
    json_path = validated_dir / "inv-validated.json"
    json_path.write_text(json.dumps(_base_invoice_dict()))

    result_csv = tmp_path / "invoices_record.csv"
    mocker.patch.dict(
        os.environ,
        {
            "VALIDATED_DIR": str(validated_dir),
            "RESULT_COLUMNS": "vendor_name;invoice_number;date;total_invoice_amount_gross",
        },
    )

    res1 = runner.invoke(app, ["record", str(json_path), "--result_csv", str(result_csv)])
    assert res1.exit_code == 0

    res2 = runner.invoke(app, ["record", str(json_path), "--result_csv", str(result_csv)])
    assert res2.exit_code == 0

    with open(result_csv, "r", newline="") as f:
        rows = list(csv.reader(f, delimiter=";"))
    assert len(rows) == 2, f"Expected header + 1 row, got {rows}"


def test_google_sheets_duplicate_check_retries(mocker):
    """check_google_sheet_duplicate retries transient Google Sheets API errors via call_with_retry."""
    from ii_workflow.record import check_google_sheet_duplicate

    mocker.patch("time.sleep", return_value=None)
    mocker.patch.dict(os.environ, {"GOOGLE_SPREADSHEET_ID": "sheet-123"})
    mocker.patch("ii_workflow.ingest.get_google_credentials", return_value=Mock())

    mock_build = mocker.patch("googleapiclient.discovery.build")
    mock_execute = mock_build.return_value.spreadsheets().values().get().execute
    mock_execute.side_effect = [
        ConnectionResetError("Transient reset"),
        {
            "values": [
                ["invoice_number", "date", "vendor_name"],
                ["INV-100", "23.12.2026", "Test Vendor GmbH"],
            ]
        },
    ]

    assert check_google_sheet_duplicate("INV-100", "2026-12-23", "Test Vendor GmbH") is True
    assert mock_execute.call_count == 2


# =============================================================================
# Phase 2: Validation Cleanup, Exit Code 3 & 1-Shot Synchronous Retry
# =============================================================================


def test_validate_zero_vat_no_recalc_warning(tmp_path, mocker, caplog_loguru):
    """Legitimate 0% VAT invoice (gross == net, tax == 0) must not emit a recalculation warning."""
    json_path = tmp_path / "donation.json"
    json_path.write_text(
        json.dumps(
            _base_invoice_dict(
                vendor_name="Neunerhaus",
                total_invoice_amount_gross=2000.0,
                total_invoice_amount_net=2000.0,
                total_invoice_amount_tax=0.0,
                total_payment_amount_gross=None,
                tax_amount_20_percent_VAT=0.0,
                net_amount_20_percent_VAT=0.0,
                net_amount_0_percent_VAT=2000.0,
            )
        )
    )
    validated_dir = tmp_path / "validated"
    mocker.patch.dict(
        os.environ,
        {"WORK_DIR": str(tmp_path), "INGEST_DIR": str(tmp_path), "VALIDATED_DIR": str(validated_dir)},
    )

    with caplog_loguru.at_level("WARNING"):
        result = runner.invoke(app, ["validate", str(json_path)])

    assert result.exit_code == 0
    assert "Recalculating net amount" not in caplog_loguru.text


def test_validate_math_failure_exits_code_3(tmp_path, mocker):
    """Math / VAT validation failures must exit with code 3 per architecture.md."""
    json_path = tmp_path / "bad_math.json"
    json_path.write_text(
        json.dumps(
            _base_invoice_dict(
                total_invoice_amount_gross=10.0,
                total_invoice_amount_net=9.2,
                total_invoice_amount_tax=0.8,
                tax_amount_20_percent_VAT=0.32,
                net_amount_20_percent_VAT=1.6,
                net_amount_10_percent_VAT=7.6,
            )
        )
    )
    validated_dir = tmp_path / "validated"
    mocker.patch.dict(
        os.environ,
        {"WORK_DIR": str(tmp_path), "INGEST_DIR": str(tmp_path), "VALIDATED_DIR": str(validated_dir)},
    )

    result = runner.invoke(app, ["validate", str(json_path)])
    assert result.exit_code == 3


def test_reextract_invoice_sync_success(tmp_path, mocker):
    """reextract_invoice_sync sends previous JSON + validation error and preserves gdrive_link."""
    from ii_workflow.ingest import reextract_invoice_sync

    pdf_path = _create_dummy_pdf(tmp_path / "Stroeck_20261223.pdf")
    previous_data = _base_invoice_dict(
        vendor_name="Ströck",
        date="2020-12-23",
        total_invoice_amount_tax=0.8,
        tax_amount_20_percent_VAT=0.32,
        gdrive_link="https://drive.google.com/file/d/orig/view",
    )
    corrected_dict = _base_invoice_dict(
        vendor_name="Ströck",
        date="2026-12-23",
        total_invoice_amount_gross=10.0,
        total_invoice_amount_net=9.2,
        total_invoice_amount_tax=0.8,
        tax_amount_10_percent_VAT=0.48,
        net_amount_10_percent_VAT=4.8,
        tax_amount_20_percent_VAT=0.32,
        net_amount_20_percent_VAT=1.6,
        gdrive_link=None,  # Model shouldn't be expected to return gdrive_link
    )

    mocker.patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"})
    mock_client_cls = mocker.patch("ii_workflow.ingest.Client")
    mock_response = Mock()
    mock_response.text = json.dumps(corrected_dict)
    mock_client_cls.return_value.models.generate_content.return_value = mock_response

    result = reextract_invoice_sync(
        pdf_path,
        previous_data,
        "Math validation failed: Sum of VAT fields (0.32) does not equal total tax (0.8)",
    )

    assert isinstance(result, InvoiceData)
    assert result.date == "2026-12-23"
    assert result.gdrive_link == "https://drive.google.com/file/d/orig/view"
    mock_client_cls.return_value.models.generate_content.assert_called_once()


def test_reextract_invoice_sync_bounded_thinking_and_retries(tmp_path, mocker):
    """reextract_invoice_sync passes thinking_config, uses GEMINI_RETRY_TIMEOUT_SECONDS, and retries at most once."""
    from ii_workflow.ingest import reextract_invoice_sync

    mocker.patch("time.sleep", return_value=None)
    pdf_path = _create_dummy_pdf(tmp_path / "Stroeck_20261223.pdf")
    previous_data = _base_invoice_dict(vendor_name="Ströck")

    mocker.patch.dict(
        os.environ,
        {
            "GEMINI_API_KEY": "test-key",
            "AI_MODEL": "gemini-2.5-flash",
            "GEMINI_RETRY_TIMEOUT_SECONDS": "45",
        },
    )
    mock_client_cls = mocker.patch("ii_workflow.ingest.Client")
    mock_gen = mock_client_cls.return_value.models.generate_content
    mock_gen.side_effect = RuntimeError("504 DEADLINE_EXCEEDED")

    with pytest.raises(RuntimeError, match="504 DEADLINE_EXCEEDED"):
        reextract_invoice_sync(pdf_path, previous_data, "VAT mismatch")

    # 1 initial call + max_retries=1 = 2 calls total (not 4)
    assert mock_gen.call_count == 2

    # Verify HTTP timeout was 45_000 ms
    client_kwargs = mock_client_cls.call_args.kwargs
    assert client_kwargs["http_options"].timeout == 45_000

    # Verify GenerateContentConfig included a bounded thinking_config
    gen_config = mock_gen.call_args.kwargs["config"]
    assert gen_config.thinking_config is not None
    assert gen_config.thinking_config.thinking_budget == 1024


def test_process_validation_retry_recovers_invoice(tmp_path, mocker):
    """When validate fails with exit code 3, process triggers 1-shot sync retry and recovers the invoice."""
    dirs = {
        "INGEST_DIR": tmp_path / "ingest",
        "INGESTED_DIR": tmp_path / "ingested",
        "VALIDATED_DIR": tmp_path / "validated",
        "JSON_ARCHIVE_DIR": tmp_path / "json_archive",
        "SCAN_ARCHIVE_DIR": tmp_path / "scan_archive",
        "ERROR_DIR": tmp_path / "error",
    }
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)

    scan_file = _create_dummy_pdf(dirs["INGEST_DIR"] / "Stroeck_20261223.pdf")
    ingested_json = dirs["INGESTED_DIR"] / "Stroeck_20261223.json"
    validated_json = dirs["VALIDATED_DIR"] / "Stroeck_20261223-validated.json"

    env_vars = {k: str(v) for k, v in dirs.items()}
    env_vars["WORK_DIR"] = str(tmp_path)
    mocker.patch.dict(os.environ, env_vars)

    bad_data = _base_invoice_dict(vendor_name="Ströck", total_invoice_amount_tax=0.8, tax_amount_20_percent_VAT=0.32)
    fixed_data = InvoiceData.model_validate(_base_invoice_dict(vendor_name="Ströck"))

    def fake_ingest_batch(paths, ingested_dir):
        ingested_json.write_text(json.dumps(bad_data))
        return [{"scan_file": scan_file, "json_path": ingested_json, "error": None}]

    mocker.patch("ii_workflow.process.ingest_batch", side_effect=fake_ingest_batch)
    mock_reextract = mocker.patch("ii_workflow.process.reextract_invoice_sync", return_value=fixed_data)

    call_count = {"n": 0}

    def fake_validate(json_path, bank_statement=None):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise typer.Exit(code=3)
        validated_json.write_text(json.dumps(fixed_data.model_dump()))

    mocker.patch("ii_workflow.process.validate_run", side_effect=fake_validate)
    mock_record = mocker.patch("ii_workflow.process.record_run")

    result = runner.invoke(app, ["process"])
    assert result.exit_code == 0
    mock_reextract.assert_called_once()
    assert call_count["n"] == 2
    mock_record.assert_called_once()
    assert (dirs["SCAN_ARCHIVE_DIR"] / "Stroeck_20261223.pdf").exists()
    assert not (dirs["ERROR_DIR"] / "Stroeck_20261223.pdf").exists()


# =============================================================================
# Phase 3: Multi-Invoice Batching, Polling State & Timeout, Drive Hardening
# =============================================================================


def test_ingest_batch_submits_single_job_for_multiple_invoices(tmp_path, mocker):
    """ingest_batch submits all invoices in ONE Gemini Batch Job and caches GDrive folder ID."""
    from ii_workflow.ingest import ingest_batch

    mocker.patch("time.sleep", return_value=None)
    ingested_dir = tmp_path / "ingested"
    ingested_dir.mkdir()

    pdfs = [
        _create_dummy_pdf(tmp_path / "inv_a.pdf"),
        _create_dummy_pdf(tmp_path / "inv_b.pdf"),
        _create_dummy_pdf(tmp_path / "inv_c.pdf"),
    ]

    mocker.patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "INGEST_DIR": "Eingang"})

    uploaded_lines = []

    def capture_upload(file, config=None):
        uploaded_lines.extend(Path(file).read_text().splitlines())
        return Mock(name="files/batch-req")

    mock_client_cls = mocker.patch("ii_workflow.ingest.Client")
    mock_client = mock_client_cls.return_value
    mock_client.files.upload.side_effect = capture_upload

    mock_job = Mock(state="JOB_STATE_SUCCEEDED", dest=Mock(file_name="files/batch-out"))
    mock_job.name = "batches/single-batch-job"
    mock_client.batches.create.return_value = mock_job
    mock_client.batches.get.return_value = mock_job

    # Return responses in reverse order to prove key-based mapping works
    response_lines = [
        json.dumps(
            {
                "key": name,
                "response": {
                    "candidates": [
                        {"content": {"parts": [{"text": json.dumps(_base_invoice_dict(invoice_number=f"NUM-{name}"))}]}}
                    ]
                },
            }
        )
        for name in ["inv_c.pdf", "inv_a.pdf", "inv_b.pdf"]
    ]
    mock_client.files.download.return_value = ("\n".join(response_lines)).encode("utf-8")

    # Mock Google Drive service: 1 folder lookup + 3 file lookups
    mock_gdrive = Mock()
    mock_gdrive.files().list().execute.side_effect = [
        {"files": [{"id": "folder-123", "name": "Eingang"}]},
        {"files": [{"id": "1", "name": "inv_a.pdf", "webViewLink": "https://drive/a"}]},
        {"files": [{"id": "2", "name": "inv_b.pdf", "webViewLink": "https://drive/b"}]},
        {"files": [{"id": "3", "name": "inv_c.pdf", "webViewLink": "https://drive/c"}]},
    ]
    mocker.patch("ii_workflow.ingest.get_gdrive_service", return_value=mock_gdrive)

    results = ingest_batch(pdfs, ingested_dir)

    assert len(results) == 3
    assert mock_client.files.upload.call_count == 1
    assert mock_client.batches.create.call_count == 1
    assert len(uploaded_lines) == 3
    assert mock_gdrive.files().list().execute.call_count == 4  # 1 folder + 3 files

    for name, expected_link in [("inv_a", "https://drive/a"), ("inv_b", "https://drive/b"), ("inv_c", "https://drive/c")]:
        out_json = ingested_dir / f"{name}.json"
        assert out_json.exists()
        parsed = json.loads(out_json.read_text())
        assert parsed["invoice_number"] == f"NUM-{name}.pdf"
        assert parsed["gdrive_link"] == expected_link


def test_ingest_batch_partial_success_isolates_failures(tmp_path, mocker):
    """If 1 of 3 items fails in a batch response, the other 2 still produce JSON outputs."""
    from ii_workflow.ingest import ingest_batch

    mocker.patch("time.sleep", return_value=None)
    mocker.patch("ii_workflow.ingest.get_gdrive_service", return_value=None)
    ingested_dir = tmp_path / "ingested"
    ingested_dir.mkdir()

    pdfs = [_create_dummy_pdf(tmp_path / f"inv_{i}.pdf") for i in range(3)]
    mocker.patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"})

    mock_client_cls = mocker.patch("ii_workflow.ingest.Client")
    mock_client = mock_client_cls.return_value
    mock_client.files.upload.return_value = Mock(name="files/req")
    mock_job = Mock(state="JOB_STATE_PARTIALLY_SUCCEEDED", dest=Mock(file_name="files/out"))
    mock_job.name = "batches/partial"
    mock_client.batches.create.return_value = mock_job
    mock_client.batches.get.return_value = mock_job

    response_lines = [
        json.dumps(
            {
                "key": "inv_0.pdf",
                "response": {"candidates": [{"content": {"parts": [{"text": json.dumps(_base_invoice_dict(invoice_number="OK-0"))}]}}]},
            }
        ),
        json.dumps({"key": "inv_1.pdf", "error": {"code": 500, "message": "Internal error"}}),
        json.dumps(
            {
                "key": "inv_2.pdf",
                "response": {"candidates": [{"content": {"parts": [{"text": json.dumps(_base_invoice_dict(invoice_number="OK-2"))}]}}]},
            }
        ),
    ]
    mock_client.files.download.return_value = ("\n".join(response_lines)).encode("utf-8")

    results = ingest_batch(pdfs, ingested_dir)
    by_name = {r["scan_file"].name: r for r in results}

    assert by_name["inv_0.pdf"]["error"] is None and by_name["inv_0.pdf"]["json_path"].exists()
    assert by_name["inv_1.pdf"]["error"] is not None and by_name["inv_1.pdf"]["json_path"] is None
    assert by_name["inv_2.pdf"]["error"] is None and by_name["inv_2.pdf"]["json_path"].exists()


@pytest.mark.parametrize("terminal_state", ["JobState.JOB_STATE_CANCELLED", "JobState.JOB_STATE_EXPIRED"])
def test_ingest_polling_handles_cancelled_and_expired(tmp_path, mocker, terminal_state):
    """JOB_STATE_CANCELLED (double L) and JOB_STATE_EXPIRED must terminate with exit code 1."""
    mocker.patch("time.sleep", return_value=None)
    mocker.patch("ii_workflow.ingest.get_gdrive_service", return_value=None)

    pdf_path = _create_dummy_pdf(tmp_path / "inv.pdf")
    mocker.patch.dict(
        os.environ,
        {"WORK_DIR": str(tmp_path), "INGESTED_DIR": str(tmp_path / "ingested"), "GEMINI_API_KEY": "test-key"},
    )

    mock_client = mocker.patch("ii_workflow.ingest.Client").return_value
    mock_client.files.upload.return_value = Mock(name="files/req")
    mock_job = Mock(state=terminal_state)
    mock_job.name = "batches/cancelled"
    mock_client.batches.create.return_value = mock_job
    mock_client.batches.get.return_value = mock_job

    result = runner.invoke(app, ["ingest", str(pdf_path)])
    assert result.exit_code == 1
    assert mock_client.batches.get.call_count == 1


def test_ingest_polling_timeout(tmp_path, mocker):
    """Exceeding GEMINI_BATCH_TIMEOUT_SECONDS aborts cleanly with exit code 1."""
    mocker.patch("time.sleep", return_value=None)
    mocker.patch("ii_workflow.ingest.get_gdrive_service", return_value=None)
    # Simulate monotonic clock advancing past timeout
    mocker.patch("time.monotonic", side_effect=[0.0, 5.0, 20.0])

    pdf_path = _create_dummy_pdf(tmp_path / "inv.pdf")
    mocker.patch.dict(
        os.environ,
        {
            "WORK_DIR": str(tmp_path),
            "INGESTED_DIR": str(tmp_path / "ingested"),
            "GEMINI_API_KEY": "test-key",
            "GEMINI_BATCH_TIMEOUT_SECONDS": "10",
        },
    )

    mock_client = mocker.patch("ii_workflow.ingest.Client").return_value
    mock_client.files.upload.return_value = Mock(name="files/req")
    mock_job = Mock(state="JobState.JOB_STATE_RUNNING")
    mock_job.name = "batches/stuck"
    mock_client.batches.create.return_value = mock_job
    mock_client.batches.get.return_value = mock_job

    result = runner.invoke(app, ["ingest", str(pdf_path)])
    assert result.exit_code == 1


def test_gdrive_lookup_escapes_quotes_and_retries(mocker):
    """get_gdrive_link escapes apostrophes in filenames and retries transient errors."""
    from ii_workflow.ingest import get_gdrive_link

    mocker.patch("time.sleep", return_value=None)
    mock_service = Mock()
    mock_list = mock_service.files().list
    mock_list().execute.side_effect = [
        ConnectionResetError("transient"),
        {"files": [{"id": "1", "name": "O'Reilly_2026.pdf", "webViewLink": "https://drive/oreilly"}]},
    ]

    link = get_gdrive_link(mock_service, "O'Reilly_2026.pdf", max_retries=2, delay=0, folder_id="folder-1")
    assert link == "https://drive/oreilly"

    # Inspect the query string passed to service.files().list(q=...)
    called_queries = [call.kwargs.get("q", "") for call in mock_list.call_args_list if "q" in call.kwargs]
    assert any("O\\'Reilly_2026.pdf" in q for q in called_queries), f"Unescaped quote in queries: {called_queries}"


# =============================================================================
# Phase 4: Enhanced Bank Statement Matching
# =============================================================================


def test_validate_bank_match_umlaut_normalization(tmp_path, mocker):
    """Vendor 'ÖBB-Personenverkehr AG' matches 'OEBB Personenverkehr' and 'Ströck' matches 'Stroeck'."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Valutadatum", "Buchungsdatum", "Betrag", "Währung", "Gegenpartei", "Bezeichnung", "Referenz", "Nachricht", "Zahlungs-ID"])
    ws.append(["23.12.2026", "23.12.2026", -45.5, "EUR", "OEBB Personenverkehr", "Payment sent to OEBB", "", "", "id1"])
    ws.append(["24.12.2026", "24.12.2026", -11.0, "EUR", "Stroeck Filiale 12", "Payment sent to Stroeck", "", "", "id2"])
    bank_path = tmp_path / "bank.xlsx"
    wb.save(bank_path)

    validated_dir = tmp_path / "validated"
    mocker.patch.dict(
        os.environ,
        {"WORK_DIR": str(tmp_path), "INGEST_DIR": str(tmp_path), "VALIDATED_DIR": str(validated_dir)},
    )

    oebb_json = tmp_path / "oebb.json"
    oebb_json.write_text(
        json.dumps(
            _base_invoice_dict(
                vendor_name="ÖBB-Personenverkehr AG",
                invoice_number="TICKET-99",
                date="2026-12-23",
                total_invoice_amount_gross=45.5,
                total_invoice_amount_net=41.36,
                total_invoice_amount_tax=4.14,
                total_payment_amount_gross=45.5,
                tax_amount_20_percent_VAT=0.0,
                net_amount_20_percent_VAT=0.0,
                tax_amount_10_percent_VAT=4.14,
                net_amount_10_percent_VAT=41.36,
            )
        )
    )

    res1 = runner.invoke(app, ["validate", str(oebb_json), "--bank_statement", str(bank_path)])
    assert res1.exit_code == 0, res1.output
    assert json.loads((validated_dir / "oebb-validated.json").read_text())["payment_method"] == "Bankkonto"

    stroeck_json = tmp_path / "stroeck.json"
    stroeck_json.write_text(
        json.dumps(
            _base_invoice_dict(
                vendor_name="Ströck-Brot GmbH",
                invoice_number="BON-77",
                date="2026-12-23",
                total_invoice_amount_gross=11.0,
                total_invoice_amount_net=10.0,
                total_invoice_amount_tax=1.0,
                total_payment_amount_gross=11.0,
                tax_amount_20_percent_VAT=0.0,
                net_amount_20_percent_VAT=0.0,
                tax_amount_10_percent_VAT=1.0,
                net_amount_10_percent_VAT=10.0,
            )
        )
    )

    res2 = runner.invoke(app, ["validate", str(stroeck_json), "--bank_statement", str(bank_path)])
    assert res2.exit_code == 0, res2.output
    assert json.loads((validated_dir / "stroeck-validated.json").read_text())["payment_method"] == "Bankkonto"


def test_validate_bank_match_referenz_and_payment_reference(tmp_path, mocker):
    """Matches invoice via payment_reference appearing in the bank statement's Referenz column."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Valutadatum", "Buchungsdatum", "Betrag", "Währung", "Gegenpartei", "Bezeichnung", "Referenz", "Nachricht", "Zahlungs-ID"])
    # Completely different counterparty name, match must come from Referenz column + payment_reference!
    ws.append(["20.12.2026", "20.12.2026", -120.0, "EUR", "Unrelated Clearinghouse", "SEPA", "RF8747BQA81L2A", "", "id-ref"])
    bank_path = tmp_path / "bank.xlsx"
    wb.save(bank_path)

    inv_json = tmp_path / "ref_inv.json"
    inv_json.write_text(
        json.dumps(
            _base_invoice_dict(
                vendor_name="Completely Different Name GmbH",
                invoice_number="INV-NO-MATCH",
                payment_reference="RF8747BQA81L2A",
                date="2026-12-01",  # 19 days apart -> only allowed for structured match (<=30 days)
            )
        )
    )

    validated_dir = tmp_path / "validated"
    mocker.patch.dict(
        os.environ,
        {"WORK_DIR": str(tmp_path), "INGEST_DIR": str(tmp_path), "VALIDATED_DIR": str(validated_dir)},
    )

    res = runner.invoke(app, ["validate", str(inv_json), "--bank_statement", str(bank_path)])
    assert res.exit_code == 0, res.output
    assert json.loads((validated_dir / "ref_inv-validated.json").read_text())["payment_method"] == "Bankkonto"


def test_validate_bank_ignores_positive_credit_rows(tmp_path, mocker):
    """Positive incoming credit rows (+120.0) must NOT match an outgoing invoice expense."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Valutadatum", "Buchungsdatum", "Betrag", "Währung", "Gegenpartei", "Bezeichnung", "Referenz", "Nachricht", "Zahlungs-ID"])
    ws.append(["23.12.2026", "23.12.2026", 120.0, "EUR", "Test Vendor GmbH", "Payment received from Test Vendor GmbH", "", "INV-100", "id-credit"])
    bank_path = tmp_path / "bank.xlsx"
    wb.save(bank_path)

    inv_json = tmp_path / "inv.json"
    inv_json.write_text(json.dumps(_base_invoice_dict()))

    validated_dir = tmp_path / "validated"
    mocker.patch.dict(
        os.environ,
        {"WORK_DIR": str(tmp_path), "INGEST_DIR": str(tmp_path), "VALIDATED_DIR": str(validated_dir)},
    )

    res = runner.invoke(app, ["validate", str(inv_json), "--bank_statement", str(bank_path)])
    assert res.exit_code == 0, res.output
    assert json.loads((validated_dir / "inv-validated.json").read_text())["payment_method"] == "bar"


def test_validate_bank_missing_optional_columns_safe(tmp_path, mocker):
    """Missing optional columns (e.g. Nachricht/Referenz) must not index row[-1] (Zahlungs-ID)."""
    wb = openpyxl.Workbook()
    ws = wb.active
    # Deliberately omit Bezeichnung, Referenz, Nachricht; put invoice_number ONLY in last column (Zahlungs-ID)
    ws.append(["Valutadatum", "Betrag", "Gegenpartei", "Zahlungs-ID"])
    ws.append(["23.12.2026", -120.0, "Unrelated Corp", "INV-100"])
    bank_path = tmp_path / "bank.xlsx"
    wb.save(bank_path)

    inv_json = tmp_path / "inv.json"
    inv_json.write_text(json.dumps(_base_invoice_dict(vendor_name="Test Vendor GmbH", invoice_number="INV-100")))

    validated_dir = tmp_path / "validated"
    mocker.patch.dict(
        os.environ,
        {"WORK_DIR": str(tmp_path), "INGEST_DIR": str(tmp_path), "VALIDATED_DIR": str(validated_dir)},
    )

    res = runner.invoke(app, ["validate", str(inv_json), "--bank_statement", str(bank_path)])
    assert res.exit_code == 0, res.output
    # Should NOT match Zahlungs-ID via row[-1] fallback!
    assert json.loads((validated_dir / "inv-validated.json").read_text())["payment_method"] == "bar"


# =============================================================================
# Phase 3b: Gemini Helium Compatibility & Startup AI Model Currency Check
# =============================================================================


def test_build_retry_thinking_config_helium_uses_thinking_level(mocker):
    """gemini-helium, gemini-4-*, gemini-3*, and *-latest must use thinking_level=LOW; only 2.5 uses thinking_budget."""
    from google.genai import types
    from ii_workflow.ingest import _build_retry_thinking_config

    mocker.patch.dict(os.environ, {}, clear=False)
    os.environ.pop("GEMINI_RETRY_THINKING_LEVEL", None)
    os.environ.pop("GEMINI_RETRY_THINKING_BUDGET", None)

    for modern_model in ["gemini-helium", "gemini-4-hydrogen", "gemini-4-neon", "gemini-3.8-flash", "gemini-flash-latest"]:
        cfg = _build_retry_thinking_config(modern_model)
        assert cfg.thinking_level == types.ThinkingLevel.LOW, f"{modern_model} should use thinking_level=LOW"
        assert cfg.thinking_budget is None, f"{modern_model} must NOT set thinking_budget (HTTP 400 on Gemini 4/Helium)"

    legacy_cfg = _build_retry_thinking_config("gemini-2.5-flash")
    assert legacy_cfg.thinking_budget == 1024
    assert legacy_cfg.thinking_level is None


def test_check_ai_model_status_helium_up_to_date(caplog_loguru):
    """Current catalog with gemini-helium logs INFO and emits no deprecation or upgrade warnings."""
    from types import SimpleNamespace
    from ii_workflow.ingest import check_ai_model_status

    mock_client = Mock()
    mock_client.models.get.return_value = SimpleNamespace(
        name="models/gemini-helium",
        display_name="Gemini Helium",
        description="Best-in-class intelligence with speed and efficiency.",
        labels={},
        model_extra={},
        supported_actions=["generateContent", "batchGenerateContent"],
    )
    mock_client.models.list.return_value = [
        SimpleNamespace(name="models/gemini-helium", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-4-neon", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-4-carbon", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-4-hydrogen", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-3.8-flash", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-3.5-flash-lite", supported_actions=["generateContent"]),
    ]

    with caplog_loguru.at_level("INFO"):
        check_ai_model_status(mock_client, "gemini-helium")

    assert "AI model check passed" in caplog_loguru.text
    assert "WARNING:" not in caplog_loguru.text


def test_check_ai_model_status_warns_on_deprecated_metadata(caplog_loguru):
    """Deprecated/retiring metadata in models.get logs a prominent WARNING."""
    from types import SimpleNamespace
    from ii_workflow.ingest import check_ai_model_status

    mock_client = Mock()
    mock_client.models.get.return_value = SimpleNamespace(
        name="models/gemini-helium",
        display_name="Gemini Helium",
        description="Deprecated: gemini-helium will shut down on 2027-06-01. Migrate to gemini-lithium.",
        labels={"lifecycle": "deprecated"},
        model_extra={"deprecationTime": "2027-06-01T00:00:00Z"},
        supported_actions=["generateContent"],
    )
    mock_client.models.list.return_value = [
        SimpleNamespace(name="models/gemini-helium", supported_actions=["generateContent"]),
    ]

    with caplog_loguru.at_level("WARNING"):
        check_ai_model_status(mock_client, "gemini-helium")

    assert "WARNING:" in caplog_loguru.text
    assert "deprecated" in caplog_loguru.text.lower()


def test_check_ai_model_status_warns_on_newer_successor_in_catalog(caplog_loguru):
    """When a newer generation or post-Helium GA successor appears in models.list(), log a WARNING."""
    from types import SimpleNamespace
    from ii_workflow.ingest import check_ai_model_status

    mock_client = Mock()
    mock_client.models.get.return_value = SimpleNamespace(
        name="models/gemini-helium",
        display_name="Gemini Helium",
        description="Fast multimodal model.",
        labels={},
        model_extra={},
        supported_actions=["generateContent"],
    )
    mock_client.models.list.return_value = [
        SimpleNamespace(name="models/gemini-helium", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-lithium", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-5-flash", supported_actions=["generateContent"]),
        # Specialized models should be ignored
        SimpleNamespace(name="models/gemini-5-tts", supported_actions=["generateContent"]),
        SimpleNamespace(name="models/gemini-nano-banana-4", supported_actions=["generateContent"]),
    ]

    with caplog_loguru.at_level("WARNING"):
        check_ai_model_status(mock_client, "gemini-helium")

    assert "WARNING:" in caplog_loguru.text
    assert "gemini-lithium" in caplog_loguru.text
    assert "gemini-5-flash" in caplog_loguru.text
    assert "gemini-5-tts" not in caplog_loguru.text


def test_check_ai_model_status_error_is_non_blocking(caplog_loguru):
    """API errors during model check must be caught and never raise."""
    from ii_workflow.ingest import check_ai_model_status

    mock_client = Mock()
    mock_client.models.get.side_effect = ConnectionError("network down")
    mock_client.models.list.side_effect = ConnectionError("network down")

    # Must not raise
    with caplog_loguru.at_level("WARNING"):
        check_ai_model_status(mock_client, "gemini-helium")
