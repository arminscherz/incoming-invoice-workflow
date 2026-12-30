import os
import re
import json
from pathlib import Path
from datetime import datetime
from pydantic import ValidationError
import typer
from loguru import logger
import openpyxl

from .models import InvoiceData, VatBreakdownItem

COMMON_VENDOR_TERMS = {
    "gmbh", "ag", "kg", "og", "gesmbh", "e.u.", "eu", "co", "ltd", "inc", "sa", "se", "gbr",
    "restaurant", "gasthaus", "gasthof", "bistro", "cafe", "café", "hotel", "markt", "filiale",
    "service", "services", "austria", "wien", "vienna", "vendor", "shop", "store", "online",
}

STOPWORDS = {
    "und", "der", "die", "das", "den", "dem", "des", "von", "vom", "mit", "fuer", "für",
    "bei", "zum", "zur", "im", "in", "am", "an", "auf", "aus", "nach", "ueber", "über",
    "and", "the", "for", "with", "at", "by", "from", "to", "of", "in", "on",
}

# Last validation error message (used by orchestrator for 1-shot sync correction retry)
_LAST_VALIDATION_ERROR: str = ""

# In-process cache for parsed bank statement transactions keyed by (resolved_path, mtime)
_BANK_STATEMENT_CACHE: dict[tuple[str, float], list[dict]] = {}


def get_last_validation_error() -> str:
    """Returns the last validation error message recorded by validate_run."""
    return _LAST_VALIDATION_ERROR


def clear_bank_cache() -> None:
    """Clears the cached parsed bank statements."""
    _BANK_STATEMENT_CACHE.clear()


def _parse_date(date_obj) -> datetime | None:
    """Helper to parse dates from string or return datetime directly."""
    if isinstance(date_obj, datetime):
        return date_obj
    if not date_obj:
        return None
    date_str = str(date_obj).split(" ")[0]

    try:
        return datetime.fromisoformat(date_str)
    except ValueError:
        pass

    try:
        return datetime.strptime(date_str, "%d.%m.%Y")
    except ValueError:
        pass

    try:
        return datetime.strptime(date_str, "%d.%m.%y")
    except ValueError:
        return None


def _normalize_text(text: str) -> str:
    """
    Normalizes German umlauts/eszett and lowercases text for reliable matching
    between invoices (e.g., 'ÖBB', 'Ströck') and bank statements (e.g., 'OEBB', 'Stroeck').
    """
    return (
        text.lower()
        .replace("ä", "ae")
        .replace("ö", "oe")
        .replace("ü", "ue")
        .replace("ß", "ss")
    )


def _get_cell(row: tuple, headers: dict[str, int], col_name: str) -> str:
    """Safely extracts a string value from a spreadsheet row by column name."""
    idx = headers.get(col_name)
    if idx is None or idx < 0 or idx >= len(row) or row[idx] is None:
        return ""
    return str(row[idx])


def load_bank_transactions(bank_path: Path) -> list[dict]:
    """
    Loads and normalizes bank transactions from an .xlsx bank statement,
    caching the parsed result by (resolved_path, mtime) to avoid re-reading per invoice.
    """
    resolved = bank_path.resolve()
    mtime = resolved.stat().st_mtime
    cache_key = (str(resolved), mtime)
    if cache_key in _BANK_STATEMENT_CACHE:
        return _BANK_STATEMENT_CACHE[cache_key]

    wb = openpyxl.load_workbook(bank_path, data_only=True)
    ws = wb.active

    headers: dict[str, int] | None = None
    transactions: list[dict] = []

    for row in ws.iter_rows(values_only=True):
        if headers is None:
            if row and "Valutadatum" in str(row) and "Betrag" in str(row):
                headers = {str(cell).strip(): idx for idx, cell in enumerate(row) if cell}
            continue

        if not any(row):
            continue

        try:
            betrag_idx = headers.get("Betrag")
            valuta_idx = headers.get("Valutadatum")
            if betrag_idx is None or valuta_idx is None:
                continue

            betrag = row[betrag_idx]
            if betrag is None:
                continue
            raw_amount = float(betrag)

            txn_date = _parse_date(row[valuta_idx])
            if not txn_date:
                continue

            gegenpartei = _normalize_text(_get_cell(row, headers, "Gegenpartei"))
            bezeichnung = _normalize_text(_get_cell(row, headers, "Bezeichnung"))
            referenz = _normalize_text(_get_cell(row, headers, "Referenz"))
            nachricht = _normalize_text(_get_cell(row, headers, "Nachricht"))
            combined_text = f"{gegenpartei} {bezeichnung} {referenz} {nachricht}".strip()
            combined_compact = re.sub(r"\s+", "", combined_text)

            transactions.append({
                "row": row,
                "txn_date": txn_date,
                "raw_amount": raw_amount,
                "txn_amount": abs(raw_amount),
                "combined_text": combined_text,
                "combined_compact": combined_compact,
            })
        except (ValueError, KeyError, TypeError, IndexError):
            continue

    _BANK_STATEMENT_CACHE[cache_key] = transactions
    return transactions


def _fail_validation(message: str) -> None:
    """Records validation error message, logs it, and exits with code 3 per architecture.md."""
    global _LAST_VALIDATION_ERROR
    _LAST_VALIDATION_ERROR = message
    logger.error(message)
    raise typer.Exit(code=3)


def validate_run(
    invoice_json: str = typer.Argument(..., help="Path to the extracted invoice JSON."),
    bank_statement: str = typer.Option(None, "--bank_statement", help="Path to the bank account data file (.xlsx)."),
):
    """
    Validate extracted invoice data and perform bank account matching.
    """
    global _LAST_VALIDATION_ERROR
    _LAST_VALIDATION_ERROR = ""

    # 1. Resolve Paths
    work_dir = Path(os.getenv("WORK_DIR", "."))
    ingest_dir = Path(os.getenv("INGEST_DIR", str(work_dir)))
    ingested_dir = Path(os.getenv("INGESTED_DIR", str(work_dir)))

    json_path = Path(invoice_json)
    if not json_path.is_absolute():
        if not json_path.exists():
            json_path = ingested_dir / invoice_json

    if not json_path.exists():
        logger.error(f"Invoice JSON not found: {json_path}")
        raise typer.Exit(code=1)

    bank_path = None
    if bank_statement:
        bank_path = Path(bank_statement)
        if not bank_path.is_absolute():
            if not bank_path.exists():
                bank_path = ingest_dir / bank_statement

        if not bank_path.exists():
            logger.error(f"Bank data file not found: {bank_path}")
            raise typer.Exit(code=1)

    if bank_path:
        logger.info(f"Validating {json_path.name} against {bank_path.name}")
    else:
        logger.info(f"Validating {json_path.name} without bank statement")

    # 2. Load Invoice JSON
    try:
        with open(json_path, "r") as f:
            data_dict = json.load(f)
    except Exception as e:
        logger.error(f"Failed to read invoice JSON: {e}")
        raise typer.Exit(code=1)

    try:
        invoice = InvoiceData.model_validate(data_dict)
    except ValidationError as e:
        _fail_validation(f"Schema validation failed for {json_path.name}: {e}")

    if not invoice.vat_breakdown:
        _fail_validation(f"Validation failed: vat_breakdown must contain at least 1 entry for {json_path.name}")

    for item in invoice.vat_breakdown:
        if item.vat_rate < 0:
            _fail_validation(f"Validation failed: negative VAT rate ({item.vat_rate}%) detected for {json_path.name}")

    # 2b. Soft Warning for 0% VAT
    for item in invoice.vat_breakdown:
        if abs(item.vat_rate) < 0.01 and item.tax_amount > 0.0:
            logger.warning(f"Inconsistent tax amount for 0% VAT detected: {item.tax_amount}. Keeping value as extracted.")

    # 2c. Invoice Date Check (> 6 months from today)
    inv_date_dt = _parse_date(invoice.date)
    if inv_date_dt:
        today = datetime.now()
        days_diff_today = abs((today.date() - inv_date_dt.date()).days)
        if days_diff_today > 182:
            logger.warning(
                f"Invoice date '{invoice.date}' differs by more than 6 months ({days_diff_today} days) "
                f"from today's date ({today.strftime('%Y-%m-%d')}) for {json_path.name}. Please verify manually."
            )

    # 3. Pre-check: Gross == Net (only recalculate when taxes or tip are actually non-zero)
    gross = invoice.total_invoice_amount_gross
    net = invoice.total_invoice_amount_net
    tax = invoice.total_invoice_amount_tax

    sum_taxes = sum(item.tax_amount for item in invoice.vat_breakdown)

    if abs(gross - net) < 0.05 and (abs(tax) > 0.0 or abs(sum_taxes) > 0.0 or invoice.tip_amount > 0.0):
        logger.warning(f"Gross amount ({gross}) equals Net amount ({net}). Recalculating net amount...")
        net = gross - invoice.tip_amount - sum_taxes
        invoice.total_invoice_amount_net = net
        logger.info(f"Recalculated Net amount: {net}")

    # 5. Gross vs Net+Tax Validation
    if abs(gross - (net + tax)) > 0.05:
        _fail_validation(f"Math validation failed: Gross ({gross}) does not equal Net ({net}) + Tax ({tax})")

    logger.success(f"Validation passed: Gross equals Net + Tax for {json_path.name}")

    if abs(sum_taxes - tax) > 0.05:
        _fail_validation(f"Math validation failed: Sum of VAT fields ({round(sum_taxes, 2)}) does not equal total tax ({tax})")

    logger.success(f"Validation passed: Tax amounts match the tax sum for {json_path.name}")

    sum_net_amounts = sum(item.net_amount for item in invoice.vat_breakdown)
    if abs(sum_net_amounts - net) > 0.05:
        _fail_validation(f"Math validation failed: Net amounts sum ({round(sum_net_amounts, 2)}) does not match total invoice net amount ({net})")

    logger.success(f"Validation passed: Net amounts match the total net amount for {json_path.name}")

    # 5b. Generic VAT Amount Consistency Check across all vat_breakdown entries
    for item in invoice.vat_breakdown:
        expected_tax = item.net_amount * (item.vat_rate / 100.0)
        if abs(item.tax_amount - expected_tax) > 0.02:
            _fail_validation(
                f"VAT amount consistency check failed for {item.vat_rate:g}%: "
                f"Actual tax ({item.tax_amount}) does not match expected tax ({round(expected_tax, 2)}) for {json_path.name}"
            )

    logger.success(f"Validation passed: VAT amounts are consistent for {json_path.name}")

    # 6. Tip Validation
    if invoice.total_payment_amount_gross is not None:
        calculated_tip = round(invoice.total_payment_amount_gross - invoice.total_invoice_amount_gross, 2)
        if abs(calculated_tip - invoice.tip_amount) > 0.05:
            logger.warning(
                f"Tip mismatch for {json_path.name}: Calculated tip ({calculated_tip}) differs from extracted tip ({invoice.tip_amount})"
            )
        else:
            logger.success(f"Validation passed: Tip calculation matches for {json_path.name} (Tip: {calculated_tip})")
    else:
        logger.info(f"Skipping tip validation for {json_path.name} (no payment amount provided)")

    # 7. Bank Matching Heuristics
    payment_method = "bar"
    target_amount = (
        invoice.total_payment_amount_gross
        if invoice.total_payment_amount_gross is not None
        else invoice.total_invoice_amount_gross
    )
    inv_amount = invoice.total_invoice_amount_gross
    invoice_date = _parse_date(invoice.date)

    cleaned_vendor = re.sub(r"(?i)\b(gmbh|ag|e\.u\.|kg|gesmbh|og|co|ltd)\b", "", invoice.vendor_name)
    cleaned_vendor = _normalize_text(cleaned_vendor)
    cleaned_vendor = re.sub(r"[^a-z0-9\s]", " ", cleaned_vendor)
    cleaned_vendor = " ".join(cleaned_vendor.split())

    normalized_common = {_normalize_text(t) for t in COMMON_VENDOR_TERMS}
    normalized_stopwords = {_normalize_text(t) for t in STOPWORDS}

    vendor_keywords = [
        w
        for w in cleaned_vendor.split()
        if len(w) > 2 and w not in normalized_stopwords and w not in normalized_common
    ]

    inv_num_clean = _normalize_text(invoice.invoice_number.strip())
    pay_ref_clean = _normalize_text(invoice.payment_reference.strip()) if invoice.payment_reference else ""
    pay_ref_compact = re.sub(r"\s+", "", pay_ref_clean)

    try:
        if bank_path:
            transactions = load_bank_transactions(bank_path)
            candidates = []

            for txn in transactions:
                # Ignore incoming credits when matching a standard positive expense invoice
                if target_amount > 0 and txn["raw_amount"] > 0:
                    continue

                txn_amount = txn["txn_amount"]
                txn_date = txn["txn_date"]
                combined_text = txn["combined_text"]
                combined_compact = txn["combined_compact"]

                # 1. Amount match evaluation
                amount_match_type = None
                if abs(txn_amount - target_amount) <= 0.05 or abs(txn_amount - inv_amount) <= 0.05:
                    amount_match_type = "exact"
                elif txn_amount > target_amount and (txn_amount - target_amount) <= max(10.0, target_amount * 0.30):
                    amount_match_type = "tip"
                elif abs(txn_amount - target_amount) <= max(5.0, target_amount * 0.15):
                    amount_match_type = "span"

                if not amount_match_type:
                    continue

                # 2. Date match evaluation
                cand_dates = []
                if invoice_date:
                    cand_dates.append(invoice_date)
                    if invoice_date.year != txn_date.year:
                        try:
                            cand_dates.append(invoice_date.replace(year=txn_date.year))
                        except ValueError:
                            pass

                if not cand_dates:
                    continue

                min_diff = min(abs((d - txn_date).days) for d in cand_dates)

                # 3. Text details match (structured invoice_number / payment_reference, exact vendor, partial keyword)
                text_match_type = None
                matched_ref = None
                matched_kws = []

                if len(inv_num_clean) >= 3 and inv_num_clean in combined_text:
                    text_match_type = "structured"
                    matched_ref = invoice.invoice_number
                elif len(pay_ref_clean) >= 3 and (
                    pay_ref_clean in combined_text or (len(pay_ref_compact) >= 3 and pay_ref_compact in combined_compact)
                ):
                    text_match_type = "structured"
                    matched_ref = invoice.payment_reference
                elif cleaned_vendor and combined_text and (cleaned_vendor in combined_text or combined_text in cleaned_vendor):
                    text_match_type = "exact_vendor"
                else:
                    for kw in vendor_keywords:
                        if kw in combined_text:
                            matched_kws.append(kw)
                    if matched_kws:
                        text_match_type = "partial_keyword"

                if not text_match_type:
                    continue

                max_allowed_days = 30 if text_match_type == "structured" else 14
                if min_diff > max_allowed_days:
                    continue

                if amount_match_type != "exact" and text_match_type == "partial_keyword" and len(matched_kws) < 2:
                    continue

                score = 0
                if text_match_type == "structured":
                    score += 100
                elif text_match_type == "exact_vendor":
                    score += 50
                elif text_match_type == "partial_keyword":
                    score += 15 * len(matched_kws)

                if amount_match_type == "exact":
                    score += 30
                elif amount_match_type == "tip":
                    score += 15
                elif amount_match_type == "span":
                    score += 5

                score -= min_diff

                candidates.append({
                    "score": score,
                    "row": txn["row"],
                    "txn_date": txn_date,
                    "txn_amount": txn_amount,
                    "text_match_type": text_match_type,
                    "amount_match_type": amount_match_type,
                    "min_diff": min_diff,
                    "matched_kws": matched_kws,
                    "matched_ref": matched_ref,
                })

            if len(candidates) > 1:
                logger.warning(
                    f"Multiple bank transactions ({len(candidates)}) match criteria for invoice {json_path.name}. "
                    "Selecting highest scoring match..."
                )

            candidates.sort(key=lambda x: x["score"], reverse=True)

            if candidates:
                best = candidates[0]
                cand_date = best["txn_date"]
                cand_amount = best["txn_amount"]
                match_type = best["text_match_type"]
                amt_match = best["amount_match_type"]
                payment_method = "Bankkonto"

                if invoice_date and invoice_date.year != cand_date.year:
                    try:
                        adj = invoice_date.replace(year=cand_date.year)
                        if abs((adj - cand_date).days) <= 14:
                            logger.warning(
                                f"Correcting invoice year in date from {invoice.date} to {adj.strftime('%Y-%m-%d')} "
                                "based on bank transaction"
                            )
                            invoice.date = adj.strftime("%Y-%m-%d")
                    except ValueError:
                        pass

                if amt_match == "tip" and cand_amount > invoice.total_invoice_amount_gross:
                    calc_tip = round(cand_amount - invoice.total_invoice_amount_gross, 2)
                    invoice.total_payment_amount_gross = cand_amount
                    if invoice.tip_amount == 0.0:
                        invoice.tip_amount = calc_tip
                        logger.info(
                            f"Updated payment amount to {cand_amount} and tip amount to {calc_tip} "
                            f"for {json_path.name} based on bank transaction"
                        )

                if match_type == "structured":
                    logger.success(
                        f"Matched bank transaction on {cand_date.date()} for amount {cand_amount} "
                        f"(Structured reference match: '{best['matched_ref']}')"
                    )
                elif match_type == "exact_vendor":
                    logger.info(
                        f"Matched bank transaction on {cand_date.date()} for amount {cand_amount} "
                        f"(Exact vendor match, amount match: {amt_match})"
                    )
                elif match_type == "partial_keyword":
                    logger.warning(
                        f"Matched bank transaction on {cand_date.date()} for amount {cand_amount} "
                        f"(Partial keyword match on {best['matched_kws']}, amount match: {amt_match}. Verify manually if correct.)"
                    )

    except Exception as e:
        logger.error(f"Error processing bank statement: {e}")
        raise typer.Exit(code=1)

    if bank_path:
        if payment_method == "Bankkonto":
            logger.success(f"Bank statement match found for {json_path.name}: payment_method set to 'Bankkonto'")
        else:
            logger.warning(f"No bank statement match found for {json_path.name}: payment_method defaults to 'bar'")
    else:
        logger.info(f"Skipping bank lookup for {json_path.name}: payment_method set to 'bar'")

    # 8. Tip to 0% VAT Allocation
    if invoice.tip_amount > 0:
        zero_items = [item for item in invoice.vat_breakdown if abs(item.vat_rate) < 0.01]
        zero_net_sum = sum(item.net_amount for item in zero_items)
        if zero_net_sum == 0:
            logger.info(f"Allocating tip amount ({invoice.tip_amount}) to 0% VAT in vat_breakdown for {json_path.name}")
            if zero_items:
                zero_items[0].net_amount = invoice.tip_amount
            else:
                invoice.vat_breakdown.append(
                    VatBreakdownItem(vat_rate=0.0, net_amount=invoice.tip_amount, tax_amount=0.0)
                )
        elif abs(invoice.tip_amount - zero_net_sum) < 0.05:
            logger.debug(f"Tip amount already matches 0% VAT net amount for {json_path.name}. Skipping allocation.")
        else:
            logger.warning(
                f"Tip amount ({invoice.tip_amount}) differs from non-zero 0% VAT net amount "
                f"({zero_net_sum}) for {json_path.name}. No automatic allocation performed."
            )

    # 9. Save Validated JSON
    invoice.payment_method = payment_method

    validated_dir = Path(os.getenv("VALIDATED_DIR", "."))
    validated_dir.mkdir(parents=True, exist_ok=True)

    output_filename = f"{json_path.stem}-validated.json"
    output_path = validated_dir / output_filename

    with open(output_path, "w") as f:
        json.dump(invoice.model_dump(), f, indent=2)

    logger.info(f"Validated data saved to {output_path}")
    typer.echo(str(output_path.absolute()))
