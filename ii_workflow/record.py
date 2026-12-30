import os
import re
import json
import csv
import html
import tempfile
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timedelta
import typer
from loguru import logger

from .models import InvoiceData

# ISO 3166-1 alpha-2 country codes plus Factur-X/EN16931 VAT prefixes (EL for Greece, XI for Northern Ireland)
VALID_ISO2_COUNTRIES = {
    "AD", "AE", "AF", "AG", "AI", "AL", "AM", "AO", "AQ", "AR", "AS", "AT", "AU", "AW", "AX", "AZ",
    "BA", "BB", "BD", "BE", "BF", "BG", "BH", "BI", "BJ", "BL", "BM", "BN", "BO", "BQ", "BR", "BS",
    "BT", "BV", "BW", "BY", "BZ", "CA", "CC", "CD", "CF", "CG", "CH", "CI", "CK", "CL", "CM", "CN",
    "CO", "CR", "CU", "CV", "CW", "CX", "CY", "CZ", "DE", "DJ", "DK", "DM", "DO", "DZ", "EC", "EE",
    "EG", "EH", "EL", "ER", "ES", "ET", "FI", "FJ", "FK", "FM", "FO", "FR", "GA", "GB", "GD", "GE",
    "GF", "GG", "GH", "GI", "GL", "GM", "GN", "GP", "GQ", "GR", "GS", "GT", "GU", "GW", "GY", "HK",
    "HM", "HN", "HR", "HT", "HU", "ID", "IE", "IL", "IM", "IN", "IO", "IQ", "IR", "IS", "IT", "JE",
    "JM", "JO", "JP", "KE", "KG", "KH", "KI", "KM", "KN", "KP", "KR", "KW", "KY", "KZ", "LA", "LB",
    "LC", "LI", "LK", "LR", "LS", "LT", "LU", "LV", "LY", "MA", "MC", "MD", "ME", "MF", "MG", "MH",
    "MK", "ML", "MM", "MN", "MO", "MP", "MQ", "MR", "MS", "MT", "MU", "MV", "MW", "MX", "MY", "MZ",
    "NA", "NC", "NE", "NF", "NG", "NI", "NL", "NO", "NP", "NR", "NU", "NZ", "OM", "PA", "PE", "PF",
    "PG", "PH", "PK", "PL", "PM", "PN", "PR", "PS", "PT", "PW", "PY", "QA", "RE", "RO", "RS", "RU",
    "RW", "SA", "SB", "SC", "SD", "SE", "SG", "SH", "SI", "SJ", "SK", "SL", "SM", "SN", "SO", "SR",
    "SS", "ST", "SV", "SX", "SY", "SZ", "TC", "TD", "TF", "TG", "TH", "TJ", "TK", "TL", "TM", "TN",
    "TO", "TR", "TT", "TV", "TW", "TZ", "UA", "UG", "UM", "US", "UY", "UZ", "VA", "VC", "VE", "VG",
    "VI", "VN", "VU", "WF", "WS", "XI", "YE", "YT", "ZA", "ZM", "ZW",
}

COUNTRY_NAME_TO_ISO2 = {
    "österreich": "AT",
    "oesterreich": "AT",
    "austria": "AT",
    "deutschland": "DE",
    "germany": "DE",
    "schweiz": "CH",
    "switzerland": "CH",
    "frankreich": "FR",
    "france": "FR",
    "italien": "IT",
    "italy": "IT",
    "spanien": "ES",
    "spain": "ES",
    "niederlande": "NL",
    "netherlands": "NL",
    "belgien": "BE",
    "belgium": "BE",
    "irland": "IE",
    "ireland": "IE",
    "finnland": "FI",
    "finland": "FI",
    "schweden": "SE",
    "sweden": "SE",
    "polen": "PL",
    "poland": "PL",
    "tschechien": "CZ",
    "czechia": "CZ",
    "czech republic": "CZ",
    "ungarn": "HU",
    "hungary": "HU",
    "slowakei": "SK",
    "slovakia": "SK",
    "slowenien": "SI",
    "slovenia": "SI",
    "großbritannien": "GB",
    "grossbritannien": "GB",
    "united kingdom": "GB",
    "uk": "GB",
    "usa": "US",
    "united states": "US",
    "united states of america": "US",
}

# Optional batch-scoped Google Sheets cache (lazy-loaded on first duplicate check)
_BATCH_SHEET_CACHE_ACTIVE: bool = False
_BATCH_SHEET_CACHE_LOADED: bool = False
_BATCH_SHEET_ROWS: list[list[str]] | None = None


def _parse_date(date_obj) -> datetime | None:
    """Helper to parse dates from string or return datetime directly."""
    if isinstance(date_obj, datetime):
        return date_obj
    if not date_obj:
        return None
    date_str = str(date_obj).split(" ")[0].strip()

    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y"):
        try:
            return datetime.strptime(date_str, fmt)
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(date_str)
    except ValueError:
        return None


def sanitize_vat_id(raw_vat: str | None) -> str | None:
    """
    Sanitizes a VAT ID for Factur-X BR-CO-09 compliance.
    Strips common prefixes/whitespace and validates the ISO 3166-1 alpha-2 (or EL/XI) prefix.
    Returns None if missing or invalid.
    """
    if not raw_vat or not isinstance(raw_vat, str):
        return None

    cleaned = raw_vat.strip()
    if not cleaned:
        return None

    # Strip leading labels such as "UID:", "UID-Nr.:", "USt-IdNr.:", "VAT ID:"
    cleaned = re.sub(
        r"^(?:uid(?:\s*-?\s*nr\.?|\s*-?\s*nummer)?|ust\.?\s*-?\s*id(?:\s*-?\s*nr\.?)?|vat(?:\s*id|\s*no\.?)?)\s*:?\s*",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"[\s\-.]", "", cleaned).upper()

    if len(cleaned) >= 4 and cleaned[:2] in VALID_ISO2_COUNTRIES and re.fullmatch(r"[A-Z]{2}[A-Z0-9]{2,14}", cleaned):
        return cleaned

    logger.warning(f"Ignoring invalid VAT ID '{raw_vat}' for ZUGFeRD (does not match ISO-2 VAT format).")
    return None


def build_synthetic_seller_id(vendor_name: str | None) -> str:
    """
    Builds a deterministic Seller identifier (BT-29) when no valid Seller VAT ID (BT-31) is present,
    satisfying Factur-X BASIC WL rule BR-CO-26.
    """
    if not vendor_name:
        return "UNKNOWN-VENDOR"

    normalized = (
        vendor_name.lower()
        .replace("ä", "ae")
        .replace("ö", "oe")
        .replace("ü", "ue")
        .replace("ß", "ss")
    )
    slug = re.sub(r"[^a-z0-9]+", "-", normalized).strip("-").upper()
    slug = slug[:35].rstrip("-")
    return slug or "UNKNOWN-VENDOR"


def normalize_country_code(country: str | None) -> str:
    """
    Normalizes country names or codes to a valid ISO 3166-1 alpha-2 country code.
    Defaults to 'AT' if missing or unrecognized.
    """
    if not country or not isinstance(country, str):
        return "AT"

    cleaned = country.strip()
    if not cleaned:
        return "AT"

    upper = cleaned.upper()
    if len(upper) == 2 and upper in VALID_ISO2_COUNTRIES and upper not in {"EL", "XI"}:
        return upper

    mapped = COUNTRY_NAME_TO_ISO2.get(cleaned.lower())
    if mapped:
        return mapped

    # Substring fallback for strings like "Österreich (AT)"
    lower = cleaned.lower()
    for name, code in COUNTRY_NAME_TO_ISO2.items():
        if name in lower:
            return code

    logger.warning(f"Unrecognized country '{country}' for ZUGFeRD CountryID; defaulting to 'AT'.")
    return "AT"


def fetch_google_sheet_rows() -> list[list[str]] | None:
    """
    Fetches all rows from the Google Worksheet tab 'Ausgaben' with retry support.
    Returns None if configuration/credentials are missing or an error occurs.
    """
    spreadsheet_id = os.getenv("GOOGLE_SPREADSHEET_ID")
    if not spreadsheet_id:
        logger.warning("GOOGLE_SPREADSHEET_ID not found in environment. Google Sheets duplicate check skipped.")
        return None

    try:
        from googleapiclient.discovery import build
        from ii_workflow.ingest import get_google_credentials, call_with_retry

        creds = get_google_credentials()
        if not creds:
            logger.warning("Failed to retrieve Google credentials. Google Sheets duplicate check skipped.")
            return None

        service = build("sheets", "v4", credentials=creds)
        request = service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id,
            range="Ausgaben",
        )
        result = call_with_retry(request.execute)
        return result.get("values", [])
    except Exception as e:
        logger.error(f"Error performing Google Sheets duplicate check: {e}")
        return None


@contextmanager
def google_sheets_batch_cache():
    """
    Context manager that enables lazy batch-scoped caching of Google Sheets 'Ausgaben' rows:
    rows are fetched once on the first duplicate check and reused for the rest of the batch.
    """
    global _BATCH_SHEET_CACHE_ACTIVE, _BATCH_SHEET_CACHE_LOADED, _BATCH_SHEET_ROWS
    prev_active = _BATCH_SHEET_CACHE_ACTIVE
    prev_loaded = _BATCH_SHEET_CACHE_LOADED
    prev_rows = _BATCH_SHEET_ROWS
    _BATCH_SHEET_CACHE_ACTIVE = True
    _BATCH_SHEET_CACHE_LOADED = False
    _BATCH_SHEET_ROWS = None
    try:
        yield
    finally:
        _BATCH_SHEET_CACHE_ACTIVE = prev_active
        _BATCH_SHEET_CACHE_LOADED = prev_loaded
        _BATCH_SHEET_ROWS = prev_rows


def check_google_sheet_duplicate(
    target_invoice_number: str,
    target_date_str: str,
    target_vendor: str,
    cached_rows: list[list[str]] | None = None,
) -> bool:
    """
    Checks if a duplicate row exists in the Google Worksheet tab 'Ausgaben'.
    Returns True if a duplicate exists, False otherwise.
    """
    global _BATCH_SHEET_CACHE_LOADED, _BATCH_SHEET_ROWS
    if cached_rows is not None:
        rows = cached_rows
    elif _BATCH_SHEET_CACHE_ACTIVE:
        if not _BATCH_SHEET_CACHE_LOADED:
            _BATCH_SHEET_ROWS = fetch_google_sheet_rows()
            _BATCH_SHEET_CACHE_LOADED = True
        rows = _BATCH_SHEET_ROWS
    else:
        rows = fetch_google_sheet_rows()

    if not rows:
        if rows is not None:
            logger.info("Google Sheet tab 'Ausgaben' is empty or doesn't exist.")
        return False

    headers = [str(h).strip().lower() for h in rows[0]]

    try:
        inv_idx = headers.index("invoice_number")
        date_idx = headers.index("date")
        vendor_idx = headers.index("vendor_name")
    except ValueError as e:
        logger.error(f"Required header not found in Google Sheet 'Ausgaben': {e}. Headers present: {headers}")
        return False

    target_date = _parse_date(target_date_str)

    for idx, row in enumerate(rows[1:], start=2):
        row_inv = str(row[inv_idx]).strip() if len(row) > inv_idx else ""
        row_date_str = str(row[date_idx]).strip() if len(row) > date_idx else ""
        row_vendor = str(row[vendor_idx]).strip() if len(row) > vendor_idx else ""

        row_date = _parse_date(row_date_str)

        if row_inv.lower() == target_invoice_number.strip().lower() and row_vendor.lower() == target_vendor.strip().lower():
            if target_date and row_date:
                if target_date.date() == row_date.date():
                    logger.warning(
                        f"Duplicate entry found in Google Sheets 'Ausgaben' (row {idx}) for invoice "
                        f"{target_invoice_number} from {target_vendor} on {target_date.strftime('%d.%m.%Y')}. Skipping append."
                    )
                    return True
            elif not target_date and not row_date:
                logger.warning(
                    f"Duplicate entry found in Google Sheets 'Ausgaben' (row {idx}) for invoice "
                    f"{target_invoice_number} from {target_vendor} (dates unparseable/missing). Skipping append."
                )
                return True

    return False


def check_csv_duplicate(
    csv_path: Path,
    target_invoice_number: str,
    target_date_str: str,
    target_vendor: str,
) -> bool:
    """
    Checks if a duplicate row already exists in the local CSV file (e.g. invoices_record.csv).
    A duplicate matches on (invoice_number, date, vendor_name).
    """
    if not csv_path.exists():
        return False

    target_date = _parse_date(target_date_str)
    target_inv_norm = target_invoice_number.strip().lower()
    target_vendor_norm = target_vendor.strip().lower()

    try:
        with open(csv_path, "r", newline="") as f:
            reader = csv.DictReader(f, delimiter=";")
            if not reader.fieldnames:
                return False

            # Map lowercase header -> actual header key
            header_map = {h.strip().lower(): h for h in reader.fieldnames if h}
            if not {"invoice_number", "date", "vendor_name"}.issubset(header_map.keys()):
                return False

            inv_key = header_map["invoice_number"]
            date_key = header_map["date"]
            vendor_key = header_map["vendor_name"]

            for idx, row in enumerate(reader, start=2):
                row_inv = str(row.get(inv_key) or "").strip()
                row_date_str = str(row.get(date_key) or "").strip()
                row_vendor = str(row.get(vendor_key) or "").strip()

                if row_inv.lower() == target_inv_norm and row_vendor.lower() == target_vendor_norm:
                    row_date = _parse_date(row_date_str)
                    if target_date and row_date:
                        if target_date.date() == row_date.date():
                            logger.warning(
                                f"Duplicate entry found in local CSV '{csv_path.name}' (row {idx}) for invoice "
                                f"{target_invoice_number} from {target_vendor} on {target_date.strftime('%d.%m.%Y')}. Skipping append."
                            )
                            return True
                    elif not target_date and not row_date:
                        logger.warning(
                            f"Duplicate entry found in local CSV '{csv_path.name}' (row {idx}) for invoice "
                            f"{target_invoice_number} from {target_vendor} (dates unparseable/missing). Skipping append."
                        )
                        return True
    except Exception as e:
        logger.warning(f"Error checking local CSV '{csv_path}' for duplicates: {e}")

    return False


def parse_recipient_address(address_str: str | None) -> dict:
    """
    Parses a comma-separated address string into ZUGFeRD components.
    Example: 'Töpfelgasse 14/7, 1140 Wien, Österreich'
    """
    result = {
        "street": "",
        "zip": "",
        "city": "",
        "country": "AT",
    }
    if not address_str:
        return result

    parts = [p.strip() for p in address_str.split(",")]
    if len(parts) >= 1:
        result["street"] = parts[0]
    if len(parts) >= 2:
        zip_city = parts[1].split(maxsplit=1)
        if len(zip_city) >= 1:
            result["zip"] = zip_city[0]
        if len(zip_city) >= 2:
            result["city"] = zip_city[1]
    if len(parts) >= 3:
        result["country"] = normalize_country_code(parts[2])
    return result


def compute_vat_csv_fields(invoice: InvoiceData) -> dict[str, float]:
    """
    Projects the flexible vat_breakdown list onto flat CSV export columns:
    - net/tax for 0%, 10%, 20% (and 13% if requested)
    - net_amount_other_percent_VAT / tax_amount_other_percent_VAT summing all rates other than 0, 10, and 20.
    """
    net_0 = tax_0 = 0.0
    net_10 = tax_10 = 0.0
    net_13 = tax_13 = 0.0
    net_20 = tax_20 = 0.0
    net_other = tax_other = 0.0

    for item in invoice.vat_breakdown:
        rate = float(item.vat_rate)
        if abs(rate - 0.0) < 0.01:
            net_0 += item.net_amount
            tax_0 += item.tax_amount
        elif abs(rate - 10.0) < 0.01:
            net_10 += item.net_amount
            tax_10 += item.tax_amount
        elif abs(rate - 20.0) < 0.01:
            net_20 += item.net_amount
            tax_20 += item.tax_amount
        else:
            net_other += item.net_amount
            tax_other += item.tax_amount
            if abs(rate - 13.0) < 0.01:
                net_13 += item.net_amount
                tax_13 += item.tax_amount

    return {
        "net_amount_0_percent_VAT": round(net_0, 2),
        "net_amount_10_percent_VAT": round(net_10, 2),
        "net_amount_13_percent_VAT": round(net_13, 2),
        "net_amount_20_percent_VAT": round(net_20, 2),
        "net_amount_other_percent_VAT": round(net_other, 2),
        "tax_amount_0_percent_VAT": round(tax_0, 2),
        "tax_amount_10_percent_VAT": round(tax_10, 2),
        "tax_amount_13_percent_VAT": round(tax_13, 2),
        "tax_amount_20_percent_VAT": round(tax_20, 2),
        "tax_amount_other_percent_VAT": round(tax_other, 2),
    }


def generate_zugferd_xml(invoice: InvoiceData) -> bytes:
    """
    Generates a ZUGFeRD/Factur-X BASIC WL compliant XML document for document-level booking.
    """
    recipient_name = os.getenv("INVOICE_RECIPIENT_NAME")
    recipient_address_str = os.getenv("INVOICE_RECIPIENT_ADDRESS")
    recipient_vat = os.getenv("INVOICE_RECIPIENT_VAT_NUMBER")

    if not recipient_name:
        recipient_name = invoice.customer_name or "Kunde"
    if not recipient_vat:
        recipient_vat = invoice.customer_vat_id

    buyer_addr = parse_recipient_address(recipient_address_str)
    seller_vat = sanitize_vat_id(invoice.vendor_vat_id)
    buyer_vat = sanitize_vat_id(recipient_vat)
    seller_country = normalize_country_code(invoice.vendor_address_country)
    buyer_country = normalize_country_code(buyer_addr["country"])

    inv_date_dt = _parse_date(invoice.date)
    if not inv_date_dt:
        inv_date_dt = datetime.now()

    issue_date_str = inv_date_dt.strftime("%Y%m%d")
    due_date_dt = inv_date_dt + timedelta(days=14)
    due_date_str = due_date_dt.strftime("%Y%m%d")

    # Build tax breakdown dynamically from vat_breakdown (coalescing duplicate rates)
    grouped: dict[float, dict[str, float]] = {}
    for item in invoice.vat_breakdown:
        if item.net_amount == 0 and item.tax_amount == 0:
            continue
        rate_key = round(float(item.vat_rate), 2)
        if rate_key not in grouped:
            grouped[rate_key] = {"basis": 0.0, "amount": 0.0}
        grouped[rate_key]["basis"] += item.net_amount
        grouped[rate_key]["amount"] += item.tax_amount

    taxes = []
    for rate_key in sorted(grouped.keys(), reverse=True):
        taxes.append({
            "rate": rate_key,
            "basis": round(grouped[rate_key]["basis"], 2),
            "amount": round(grouped[rate_key]["amount"], 2),
            "category": "Z" if abs(rate_key) < 0.01 else "S",
        })

    if not taxes:
        rate = 20.0 if invoice.total_invoice_amount_tax > 0 else 0.0
        taxes.append({
            "rate": rate,
            "basis": invoice.total_invoice_amount_net,
            "amount": invoice.total_invoice_amount_tax,
            "category": "S" if rate > 0 else "Z",
        })

    # Option A: Include tip in XML totals when tip was allocated into net_amount_0_percent_VAT
    taxes_basis_sum = round(sum(t["basis"] for t in taxes), 2)
    taxes_amount_sum = round(sum(t["amount"] for t in taxes), 2)

    if invoice.tip_amount > 0 and abs(taxes_basis_sum - (invoice.total_invoice_amount_net + invoice.tip_amount)) <= 0.05:
        xml_net_total = taxes_basis_sum
        xml_tax_total = taxes_amount_sum
        xml_grand_total = round(xml_net_total + xml_tax_total, 2)
    else:
        xml_net_total = round(invoice.total_invoice_amount_net, 2)
        xml_tax_total = round(invoice.total_invoice_amount_tax, 2)
        xml_grand_total = round(invoice.total_invoice_amount_gross, 2)

    xml_parts = []
    xml_parts.append(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rsm:CrossIndustryInvoice '
        'xmlns:qdt="urn:un:unece:uncefact:data:standard:QualifiedDataType:100" '
        'xmlns:ram="urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100" '
        'xmlns:rsm="urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100" '
        'xmlns:udt="urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
    )

    xml_parts.append('  <rsm:ExchangedDocumentContext>')
    xml_parts.append('    <ram:BusinessProcessSpecifiedDocumentContextParameter>')
    xml_parts.append('      <ram:ID>A1</ram:ID>')
    xml_parts.append('    </ram:BusinessProcessSpecifiedDocumentContextParameter>')
    xml_parts.append('    <ram:GuidelineSpecifiedDocumentContextParameter>')
    xml_parts.append('      <ram:ID>urn:factur-x.eu:1p0:basicwl</ram:ID>')
    xml_parts.append('    </ram:GuidelineSpecifiedDocumentContextParameter>')
    xml_parts.append('  </rsm:ExchangedDocumentContext>')

    xml_parts.append('  <rsm:ExchangedDocument>')
    xml_parts.append(f'    <ram:ID>{html.escape(invoice.invoice_number)}</ram:ID>')
    xml_parts.append('    <ram:TypeCode>380</ram:TypeCode>')
    xml_parts.append('    <ram:IssueDateTime>')
    xml_parts.append(f'      <udt:DateTimeString format="102">{issue_date_str}</udt:DateTimeString>')
    xml_parts.append('    </ram:IssueDateTime>')
    xml_parts.append('  </rsm:ExchangedDocument>')

    xml_parts.append('  <rsm:SupplyChainTradeTransaction>')
    xml_parts.append('    <ram:ApplicableHeaderTradeAgreement>')

    # Seller details (BT-29 fallback if no valid BT-31 Seller VAT ID exists -> satisfies BR-CO-26)
    xml_parts.append('      <ram:SellerTradeParty>')
    if not seller_vat:
        synthetic_id = build_synthetic_seller_id(invoice.vendor_name)
        logger.info(f"No valid Seller VAT ID for '{invoice.vendor_name}'; using synthetic Seller ID (BT-29): {synthetic_id}")
        xml_parts.append(f'        <ram:ID>{html.escape(synthetic_id)}</ram:ID>')
    xml_parts.append(f'        <ram:Name>{html.escape(invoice.vendor_name)}</ram:Name>')
    xml_parts.append('        <ram:PostalTradeAddress>')
    if invoice.vendor_address_zip:
        xml_parts.append(f'          <ram:PostcodeCode>{html.escape(invoice.vendor_address_zip)}</ram:PostcodeCode>')
    if invoice.vendor_address_street:
        xml_parts.append(f'          <ram:LineOne>{html.escape(invoice.vendor_address_street)}</ram:LineOne>')
    if invoice.vendor_address_city:
        xml_parts.append(f'          <ram:CityName>{html.escape(invoice.vendor_address_city)}</ram:CityName>')
    xml_parts.append(f'          <ram:CountryID>{html.escape(seller_country)}</ram:CountryID>')
    xml_parts.append('        </ram:PostalTradeAddress>')
    if seller_vat:
        xml_parts.append('        <ram:SpecifiedTaxRegistration>')
        xml_parts.append(f'          <ram:ID schemeID="VA">{html.escape(seller_vat)}</ram:ID>')
        xml_parts.append('        </ram:SpecifiedTaxRegistration>')
    xml_parts.append('      </ram:SellerTradeParty>')

    # Buyer details
    xml_parts.append('      <ram:BuyerTradeParty>')
    xml_parts.append(f'        <ram:Name>{html.escape(recipient_name)}</ram:Name>')
    xml_parts.append('        <ram:PostalTradeAddress>')
    if buyer_addr["zip"]:
        xml_parts.append(f'          <ram:PostcodeCode>{html.escape(buyer_addr["zip"])}</ram:PostcodeCode>')
    if buyer_addr["street"]:
        xml_parts.append(f'          <ram:LineOne>{html.escape(buyer_addr["street"])}</ram:LineOne>')
    if buyer_addr["city"]:
        xml_parts.append(f'          <ram:CityName>{html.escape(buyer_addr["city"])}</ram:CityName>')
    xml_parts.append(f'          <ram:CountryID>{html.escape(buyer_country)}</ram:CountryID>')
    xml_parts.append('        </ram:PostalTradeAddress>')
    if buyer_vat:
        xml_parts.append('        <ram:SpecifiedTaxRegistration>')
        xml_parts.append(f'          <ram:ID schemeID="VA">{html.escape(buyer_vat)}</ram:ID>')
        xml_parts.append('        </ram:SpecifiedTaxRegistration>')
    xml_parts.append('      </ram:BuyerTradeParty>')

    xml_parts.append('    </ram:ApplicableHeaderTradeAgreement>')
    xml_parts.append('    <ram:ApplicableHeaderTradeDelivery/>')

    xml_parts.append('    <ram:ApplicableHeaderTradeSettlement>')
    currency = invoice.currency or "EUR"
    xml_parts.append(f'      <ram:InvoiceCurrencyCode>{html.escape(currency)}</ram:InvoiceCurrencyCode>')

    if invoice.iban:
        xml_parts.append('      <ram:SpecifiedTradeSettlementPaymentMeans>')
        xml_parts.append('        <ram:TypeCode>42</ram:TypeCode>')
        xml_parts.append('        <ram:PayeePartyCreditorFinancialAccount>')
        xml_parts.append(f'          <ram:IBANID>{html.escape(invoice.iban)}</ram:IBANID>')
        xml_parts.append('        </ram:PayeePartyCreditorFinancialAccount>')
        xml_parts.append('      </ram:SpecifiedTradeSettlementPaymentMeans>')

    for tax in taxes:
        xml_parts.append('      <ram:ApplicableTradeTax>')
        xml_parts.append(f'        <ram:CalculatedAmount>{tax["amount"]:.2f}</ram:CalculatedAmount>')
        xml_parts.append('        <ram:TypeCode>VAT</ram:TypeCode>')
        xml_parts.append(f'        <ram:BasisAmount>{tax["basis"]:.2f}</ram:BasisAmount>')
        xml_parts.append(f'        <ram:CategoryCode>{tax["category"]}</ram:CategoryCode>')
        xml_parts.append(f'        <ram:RateApplicablePercent>{tax["rate"]:g}</ram:RateApplicablePercent>')
        xml_parts.append('      </ram:ApplicableTradeTax>')

    xml_parts.append('      <ram:SpecifiedTradePaymentTerms>')
    xml_parts.append('        <ram:DueDateDateTime>')
    xml_parts.append(f'          <udt:DateTimeString format="102">{due_date_str}</udt:DateTimeString>')
    xml_parts.append('        </ram:DueDateDateTime>')
    xml_parts.append('      </ram:SpecifiedTradePaymentTerms>')

    xml_parts.append('      <ram:SpecifiedTradeSettlementHeaderMonetarySummation>')
    xml_parts.append(f'        <ram:LineTotalAmount>{xml_net_total:.2f}</ram:LineTotalAmount>')
    xml_parts.append(f'        <ram:TaxBasisTotalAmount>{xml_net_total:.2f}</ram:TaxBasisTotalAmount>')
    xml_parts.append(f'        <ram:TaxTotalAmount currencyID="{html.escape(currency)}">{xml_tax_total:.2f}</ram:TaxTotalAmount>')
    xml_parts.append(f'        <ram:GrandTotalAmount>{xml_grand_total:.2f}</ram:GrandTotalAmount>')
    xml_parts.append(f'        <ram:DuePayableAmount>{xml_grand_total:.2f}</ram:DuePayableAmount>')
    xml_parts.append('      </ram:SpecifiedTradeSettlementHeaderMonetarySummation>')

    xml_parts.append('    </ram:ApplicableHeaderTradeSettlement>')
    xml_parts.append('  </rsm:SupplyChainTradeTransaction>')
    xml_parts.append('</rsm:CrossIndustryInvoice>')

    return "\n".join(xml_parts).encode("utf-8")


def record_run(
    invoice_json: str = typer.Argument(..., help="Path to the validated invoice JSON."),
    result_csv: str = typer.Option("invoices_record.csv", "--result_csv", help="Filename or path for the output CSV."),
    scan_file: str = typer.Option(None, "--scan_file", help="Path to the scanned PDF invoice file."),
    scan_archive_dir: str = typer.Option(None, "--scan_archive_dir", help="Directory where the generated ZUGFeRD PDF should be stored."),
):
    """
    Appends validated invoice data to a master CSV file, preventing duplicate entries.
    Atomically generates and embeds ZUGFeRD BASIC WL XML in the scan file BEFORE appending to CSV.
    """
    validated_dir = Path(os.getenv("VALIDATED_DIR", "."))

    json_path = Path(invoice_json)
    if not json_path.is_absolute():
        if not json_path.exists():
            json_path = validated_dir / invoice_json

    if not json_path.exists():
        logger.error(f"Invoice JSON not found: {json_path}")
        raise typer.Exit(code=1)

    csv_path = Path(result_csv)
    if not csv_path.is_absolute():
        csv_path = Path.cwd() / result_csv

    result_columns_str = os.getenv("RESULT_COLUMNS")
    if not result_columns_str:
        logger.error("RESULT_COLUMNS environment variable must be set (e.g., 'vendor_name;invoice_number;date').")
        raise typer.Exit(code=1)

    columns = [col.strip() for col in result_columns_str.split(";")]

    # Load and validate JSON data
    try:
        with open(json_path, "r") as f:
            data_dict = json.load(f)
        invoice = InvoiceData.model_validate(data_dict)
    except Exception as e:
        logger.error(f"Failed to parse invoice JSON: {e}")
        raise typer.Exit(code=1)

    invoice_dict = invoice.model_dump()
    # Project flexible vat_breakdown onto flat CSV columns (0%, 10%, 20%, other)
    invoice_dict.update(compute_vat_csv_fields(invoice))

    for key, value in invoice_dict.items():
        if isinstance(value, float):
            invoice_dict[key] = f"{value:.2f}".replace(".", ",")
        elif key == "date" and isinstance(value, str):
            try:
                dt = datetime.fromisoformat(value)
                invoice_dict[key] = dt.strftime("%d.%m.%Y")
            except ValueError:
                pass

    # Duplicate checking against both local CSV and Google Sheets
    target_invoice_number = str(invoice_dict.get("invoice_number", ""))
    target_date = str(invoice_dict.get("date", ""))
    target_vendor = str(invoice_dict.get("vendor_name", ""))

    if check_csv_duplicate(csv_path, target_invoice_number, target_date, target_vendor):
        raise typer.Exit(code=0)

    if check_google_sheet_duplicate(target_invoice_number, target_date, target_vendor):
        raise typer.Exit(code=0)

    # Atomic Step A: Generate ZUGFeRD / Factur-X PDF BEFORE appending to CSV
    original_scan_path: Path | None = None
    temp_converted_pdf: Path | None = None
    output_pdf: Path | None = None

    if scan_file and scan_archive_dir:
        scan_path = Path(scan_file)
        archive_dir = Path(scan_archive_dir)

        if not scan_path.is_absolute():
            ingest_dir = os.getenv("INGEST_DIR", "ingest")
            resolved_scan_path = Path.cwd() / ingest_dir / scan_file
            if resolved_scan_path.exists():
                scan_path = resolved_scan_path

        if not scan_path.exists():
            logger.error(f"Scan file not found: {scan_file}")
            raise typer.Exit(code=3)

        original_scan_path = scan_path
        archive_dir.mkdir(parents=True, exist_ok=True)
        pdf_input_path = scan_path

        if scan_path.suffix.lower() in [".png", ".jpg", ".jpeg"]:
            try:
                from PIL import Image
                logger.info(f"Converting scan image {scan_path.name} to temporary PDF...")
                fd, tmp_conv_name = tempfile.mkstemp(suffix=".pdf", dir=str(archive_dir))
                os.close(fd)
                temp_converted_pdf = Path(tmp_conv_name)
                with Image.open(scan_path) as img:
                    img.convert("RGB").save(temp_converted_pdf, "PDF")
                pdf_input_path = temp_converted_pdf
            except Exception as e:
                if temp_converted_pdf and temp_converted_pdf.exists():
                    temp_converted_pdf.unlink(missing_ok=True)
                logger.error(f"Image conversion failed in record step: {e}")
                raise typer.Exit(code=3)

        output_pdf = archive_dir / f"{scan_path.stem}.pdf"
        temp_output_pdf: Path | None = None

        try:
            import facturx
            logger.info(f"Generating ZUGFeRD/Factur-X BASIC WL XML for {scan_path.name}...")
            xml_bytes = generate_zugferd_xml(invoice)

            fd, tmp_out_name = tempfile.mkstemp(suffix=".pdf", dir=str(archive_dir))
            os.close(fd)
            temp_output_pdf = Path(tmp_out_name)

            logger.info(f"Embedding XML into {scan_path.name} to produce hybrid PDF/A-3...")
            facturx.generate_from_file(
                pdf_file=str(pdf_input_path),
                xml=xml_bytes,
                flavor="factur-x",
                level="basicwl",
                afrelationship="data",
                output_pdf_file=str(temp_output_pdf),
            )

            os.replace(str(temp_output_pdf), str(output_pdf))
            temp_output_pdf = None
            logger.success(f"Successfully generated hybrid ZUGFeRD PDF at {output_pdf}")
        except Exception as e:
            if temp_output_pdf and temp_output_pdf.exists():
                temp_output_pdf.unlink(missing_ok=True)
            if temp_converted_pdf and temp_converted_pdf.exists():
                temp_converted_pdf.unlink(missing_ok=True)
            logger.error(f"ZUGFeRD/Factur-X generation failed: {e}")
            raise typer.Exit(code=3)

    # Atomic Step B: Append to CSV (only after ZUGFeRD succeeded)
    file_exists = csv_path.exists()
    try:
        with open(csv_path, "a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=columns, delimiter=";", extrasaction="ignore")
            if not file_exists:
                writer.writeheader()
            writer.writerow(invoice_dict)
    except Exception as e:
        # Roll back generated ZUGFeRD PDF if CSV append fails
        if output_pdf and output_pdf.exists():
            output_pdf.unlink(missing_ok=True)
        if temp_converted_pdf and temp_converted_pdf.exists():
            temp_converted_pdf.unlink(missing_ok=True)
        logger.error(f"Failed to write to CSV {csv_path}: {e}")
        raise typer.Exit(code=1)

    logger.success(f"Recorded data for {json_path.name} to {csv_path.name}")

    # Atomic Step C: Clean up original scan file and any temp converted PDF after full success
    if temp_converted_pdf and temp_converted_pdf.exists():
        temp_converted_pdf.unlink(missing_ok=True)
    if original_scan_path and original_scan_path.exists():
        original_scan_path.unlink()
        logger.info(f"Cleaned up original scan file: {original_scan_path.name}")

    typer.echo(str(csv_path.absolute()))
