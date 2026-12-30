# MOC: Workflow Robustness & Performance Improvements

## Goal

Harden the end-to-end `ii_workflow` pipeline (Phases 1–4) based on production run failure analysis to eliminate data-integrity risks, ZUGFeRD/Factur-X rejection errors, brittle single-shot OCR math failures, 60+ minute serial batch latencies, polling infinite-loop/hang bugs, and bank-statement matching gaps.

## Functional Requirements

### Phase 1: Atomic Recording, Local Duplicate Check & Robust ZUGFeRD/Factur-X

- **Dual Duplicate Checking (`record`)**:
  - Check for duplicate `(invoice_number, date, vendor_name)` against **both** the local `invoices_record.csv` (if it exists) **and** the Google Sheets `Ausgaben` tab.
  - Wrap Google Sheets API calls in `call_with_retry`.
  - Support caching Google Sheets rows across a `process` batch run so credentials and sheet data are fetched once per batch instead of once per invoice.
  - If a duplicate is found in either source, log a warning, skip writing/ZUGFeRD, and exit with code `0`.
- **Atomic `record_run` Execution Order**:
  - Generate and validate the ZUGFeRD/Factur-X hybrid PDF **before** appending to `invoices_record.csv`.
  - Write the hybrid PDF to a temporary file inside `scan_archive_dir`, then atomically move it into place only after `facturx.generate_from_file` succeeds.
  - Append the row to `invoices_record.csv` only after ZUGFeRD succeeds (or when ZUGFeRD is not requested).
  - Delete the original `scan_file` only after both ZUGFeRD PDF creation and CSV append succeed.
  - On ZUGFeRD failure: clean up any temp file, leave `invoices_record.csv` untouched, preserve the original `scan_file`, and exit with code `3`.
- **Robust ZUGFeRD/Factur-X BASIC WL XML**:
  - **VAT ID Sanitization (`BR-CO-09`)**: Strip whitespace and common prefixes (e.g., `UID:`, `UID-Nr.:`, `VAT:`) from `vendor_vat_id` and buyer VAT ID, uppercase, and verify ISO 3166-1 alpha-2 prefix (or `EL` for Greece) followed by alphanumeric characters. If invalid, log a warning and omit `<ram:SpecifiedTaxRegistration>`.
  - **Synthetic Seller ID Fallback (`BR-CO-26` / `BT-29`)**: When no valid `vendor_vat_id` is available (e.g., charity donation receipts, Kleinbetragsrechnungen, Kleinunternehmer, or missed OCR), emit a deterministic Seller identifier `<ram:ID>` inside `<ram:SellerTradeParty>` derived from `vendor_name` (uppercase alphanumeric/hyphen slug, max 35 chars, fallback `UNKNOWN-VENDOR`).
  - **Country Code Normalization (`CountryID`)**: Normalize vendor country values (e.g., `Österreich` / `Austria` → `AT`, `Deutschland` / `Germany` → `DE`, `Schweiz` / `Switzerland` → `CH`, etc.) to valid ISO 3166-1 alpha-2 codes, defaulting to `AT` with a warning if unrecognized.
  - **Consistent Tip Totals (Option A)**: When `tip_amount > 0` has been allocated to `net_amount_0_percent_VAT`, compute `LineTotalAmount`, `TaxBasisTotalAmount`, `TaxTotalAmount`, `GrandTotalAmount`, and `DuePayableAmount` consistently from the tax breakdown so the XML totals include the tip and match the sum of `ApplicableTradeTax/BasisAmount` + `CalculatedAmount` to the exact cent.

### Phase 2: Extraction Accuracy & Validation-Driven 1-Shot Retry

- **Improved Gemini Extraction Prompt (`ingest`)**:
  - Explicitly instruct Gemini to extract vendor VAT IDs (UID) even from receipt footers/small print, verify arithmetic consistency across all VAT buckets (`0%`, `10%`, `13%`, `20%`), and use the provided filename and current date as sanity hints for faded/ambiguous dates (e.g., `2026` vs `2020`).
  - Pass `Filename: <name>` and `Current date: <YYYY-MM-DD>` as an additional text part alongside the inline PDF data.
- **Synchronous 1-Shot Correction Retry (`ingest` + `process`)**:
  - Provide `reextract_invoice_sync(invoice_path, previous_data, validation_error)` using synchronous `client.models.generate_content` (wrapped in `call_with_retry`) with structured `InvoiceData` output, passing the PDF, previous JSON, and exact validation error message. Preserve the existing `gdrive_link`.
  - Keep synchronous correction fast and bounded to prevent multi-minute `504 DEADLINE_EXCEEDED` stalls:
    - Cap retries to `max_retries=1` (2 attempts max instead of 4) and use a dedicated shorter HTTP timeout (`GEMINI_RETRY_TIMEOUT_SECONDS`, default `60`s).
    - Support optional `AI_RETRY_MODEL` override (defaulting to `AI_MODEL`).
    - Bound model reasoning via `types.ThinkingConfig`: honor explicit `GEMINI_RETRY_THINKING_LEVEL` (e.g., `LOW`) or `GEMINI_RETRY_THINKING_BUDGET` (integer tokens) if set; default to `thinking_level=LOW` for all Gemini 3+, Gemini 4 (`gemini-helium`, `gemini-4-*`), and `*-latest` models (since `thinking_budget` returns HTTP 400 on Gemini 4 / Helium), and fall back to `thinking_budget=1024` only for legacy `gemini-2.5*` models.
    - Support optional `AI_THINKING_LEVEL` env var for Batch API requests and set default `AI_MODEL` fallback to `gemini-helium`.
    - Instruct Gemini in the correction prompt never to force-fit numbers into an incorrect VAT bucket if a receipt is genuinely illegible.
  - In `process_run`, if `validate_run` exits with code `3` (validation error), call `reextract_invoice_sync` once, overwrite the intermediate JSON, and re-run `validate_run` once before moving the file to `ERROR_DIR`.
- **Clean Validation Behavior (`validate`)**:
  - Suppress the false-positive `"Gross amount equals Net amount. Recalculating net amount..."` warning when `total_invoice_amount_tax == 0` and all individual `tax_amount_*` fields are `0` (valid 0%-VAT invoices).
  - Exit with code `3` (Validation Error, matching `.agent/context/architecture.md`) for math and VAT consistency validation failures instead of code `1`.

### Phase 3: Multi-Invoice Batching & Polling/Network Resilience

- **Single Combined Gemini Batch Job (`ingest` + `process`)**:
  - Add `ingest_batch(invoice_paths, ingested_dir)` in `ii_workflow/ingest.py`:
    - Converts any image files (`.png`, `.jpg`, `.jpeg`) to `.pdf` before building the batch request.
    - Constructs a **single** multi-line JSONL file containing all invoices, keyed by filename (`"key": pdf_path.name`), submits **one** Gemini Batch Job, and polls once.
    - Maps responses back by key (with positional fallback if keys are omitted), handles per-item extraction errors without failing the remaining invoices, and fetches Google Drive links using a single cached Drive service and folder ID.
  - Keep single-file `ii-ingest` CLI (`ingest_run`) fully functional using shared request-building, polling, and parsing helpers.
  - Update `process_run` to run `ingest_batch` once for all files in `INGEST_DIR`, then iterate over each invoice for `validate` (with 1-shot retry) → `record` → archiving & summary.
- **Polling, Timeout & Drive Resilience (`ingest`)**:
  - Handle all terminal `google.genai.types.JobState` values explicitly:
    - Success: `JOB_STATE_SUCCEEDED`, `JOB_STATE_PARTIALLY_SUCCEEDED`, `COMPLETED` (log warning on `PARTIALLY_SUCCEEDED`).
    - Failure: `JOB_STATE_FAILED`, `JOB_STATE_CANCELLED`, `JOB_STATE_CANCELED`, `JOB_STATE_EXPIRED`.
  - Configure HTTP client timeout (`GEMINI_HTTP_TIMEOUT_SECONDS`, default `120`s) via `types.HttpOptions` and maximum batch polling duration (`GEMINI_BATCH_TIMEOUT_SECONDS`, default `3600`s) so hung connections or stalled jobs fail cleanly.
  - Wrap Google Drive `files().list().execute()` calls in `call_with_retry`, escape single quotes in Drive query filenames, and reuse the resolved folder ID across files in a batch.

- **AI Model Currency & Deprecation Check (`ingest`)**:
  - Add a non-blocking startup check `check_ai_model_status(client, model_name)` executed automatically once per `ingest_batch` / `ingest_run`:
    1. **Model Metadata / Deprecation Inspection (`client.models.get`)**: Inspects the configured model's metadata (`description`, `display_name`, `labels`, and extra REST lifecycle fields such as `stage` / `lifecycleStage` / `deprecationTime` / `replacementModel`). Logs a `WARNING` if the model is marked deprecated, retiring, or not found.
    2. **Live Catalog Discovery (`client.models.list`)**: Scans active general-purpose `generateContent` Gemini models (excluding specialized media/audio/embedding/preview/cyber models) and logs a `WARNING` with a link to `https://aistudio.google.com/docs/choosing-a-model` if:
       - The configured model is no longer present in the active catalog,
       - The configured model is a known superseded model (e.g., `gemini-2.5-*`, `gemini-3.6/3.7/3.8-flash`, `gemini-4-argon`, `gemini-4-hydrogen`), or
       - Newer successor models appear in the catalog (e.g., a newer major generation like `gemini-5-*`, `gemini-4.5-*`, or a new GA element-named model beyond the current Gemini 4 baseline `{helium, hydrogen, neon, carbon, argon}`).
    3. **Clean Up-to-Date Output & Failure Isolation**: When `gemini-helium` is active and no newer general-purpose successor is present, logs a single `INFO` line (`AI model check passed`). Any API/network error during the check is logged and swallowed so it **never** blocks or fails invoice processing.

### Phase 4: Enhanced Bank Statement Matching

- **Umlaut / Transliteration Normalization (`validate`)**:
  - Normalize German umlauts (`ä→ae`, `ö→oe`, `ü→ue`, `ß→ss`) on both vendor name/keywords and bank statement text so entries like `ÖBB` ↔ `OEBB` and `Ströck` ↔ `Stroeck` match reliably.
- **`Referenz` Column & `payment_reference` Matching**:
  - Include the bank statement's `Referenz` column in the searchable transaction text.
  - Check both `invoice.invoice_number` and `invoice.payment_reference` (normalized, length ≥ 3) as high-confidence `structured` matches.
- **Debit/Credit Sign Filtering & Safe Column Access**:
  - Skip positive incoming credits (`Betrag > 0`) when matching normal positive incoming invoices (`target_amount > 0`).
  - Safely read optional bank columns via a helper that returns `""` when a header is missing (fixing the `headers.get(..., -1)` negative-index bug).
- **Batch Caching**:
  - Extract `load_bank_transactions(bank_path)` so `process_run` loads the `.xlsx` bank statement once per batch and passes the pre-parsed transactions to `validate_run` (keeping CLI `--bank_statement` fully backward-compatible).

## Implementation Details

### Affected Modules

1. `ii_workflow/record.py`:
   - `check_csv_duplicate(...)`, `fetch_google_sheet_rows()`, retry-wrapped `check_google_sheet_duplicate(..., cached_rows=None)`.
   - `sanitize_vat_id(...)`, `build_synthetic_seller_id(...)`, `normalize_country_code(...)`.
   - Updated `generate_zugferd_xml(...)` with `BT-29` fallback, sanitized VAT IDs, normalized country codes, and Option A tip-consistent monetary summation.
   - Reordered atomic `record_run(...)` (duplicate checks → ZUGFeRD temp file & atomic move → CSV append → original scan cleanup).
2. `ii_workflow/ingest.py`:
   - Shared helpers: `_build_extraction_request(...)`, `_poll_batch_job(...)`, `_parse_batch_results(...)`, `_normalize_job_state(...)`, `_create_genai_client(...)`, `_build_retry_thinking_config(...)`, `check_ai_model_status(...)`.
   - Default `AI_MODEL` updated to `gemini-helium`; `_build_retry_thinking_config(...)` uses `thinking_level=LOW` for all non-2.5 models (`gemini-helium`, `gemini-4-*`, `gemini-3*`, `*-latest`) and `thinking_budget=1024` only for `gemini-2.5*`.
   - `ingest_batch(invoice_paths, ingested_dir)` for true multi-invoice batching with keyed JSONL, once-per-batch `check_ai_model_status(...)`, and cached GDrive service/folder lookup.
   - `reextract_invoice_sync(invoice_path, previous_data, validation_error)` for fast, bounded 1-shot validation correction.
   - Hardened `get_gdrive_folder_id` / `get_gdrive_link` with `call_with_retry` and query escaping.
3. `ii_workflow/validate.py`:
   - `_normalize_text(...)`, `_get_cell(...)`, `load_bank_transactions(bank_path)`.
   - Updated `validate_run(...)` accepting optional `bank_transactions` and optional `error_out` / raising `typer.Exit(code=3)` on validation errors.
   - Suppress noisy 0%-VAT Gross==Net warning, filter out credit rows (`Betrag > 0`), include `Referenz` and `payment_reference`, apply umlaut normalization.
4. `ii_workflow/process.py`:
   - Run `ingest_batch` once for all files in `INGEST_DIR`.
   - Pre-load bank transactions and Google Sheets rows once per batch.
   - On validation failure (exit code `3`), trigger 1-shot `reextract_invoice_sync` and retry `validate_run` once before routing to `ERROR_DIR`.

## Testing Strategy

All external dependencies (Gemini API, Google Drive/Sheets API, filesystem via `tmp_path`, `time.sleep`) are mocked using `pytest` and `pytest-mock`. No test artifacts are left behind.

### New Test Suite: `tests/test_robustness.py` (plus updates to existing unit tests if signatures/orchestration mocks change)

- **Phase 1 Tests**:
  - `test_zugferd_missing_vendor_vat_uses_synthetic_seller_id`: Missing `vendor_vat_id` emits `<ram:ID>` (`BT-29`) and passes both `facturx.xml_check_xsd` and `facturx.xml_check_schematron`.
  - `test_zugferd_malformed_vat_and_country_sanitized`: Dirty VAT (`"UID: ATU 12345678"` → `"ATU12345678"`), invalid VAT (`"123/456"` → fallback `BT-29`), and full country name (`"Österreich"` → `"AT"`) all pass XSD + Schematron.
  - `test_zugferd_tip_option_a_consistent_totals`: Invoice with `tip_amount > 0` allocated to `net_amount_0_percent_VAT` produces XML where `TaxBasisTotalAmount`, `GrandTotalAmount`, and `DuePayableAmount` include the tip and match the sum of `ApplicableTradeTax` entries, passing XSD + Schematron.
  - `test_record_atomic_no_csv_row_on_zugferd_failure`: Simulated `facturx.generate_from_file` failure exits with code `3`, preserves the original scan PDF, and writes **nothing** to `invoices_record.csv`.
  - `test_record_local_csv_duplicate_check`: Second invocation with the same `(invoice_number, date, vendor_name)` against an existing `invoices_record.csv` skips writing (even when Google Sheets returns `False`) and exits with code `0`.
  - `test_google_sheets_duplicate_check_retries`: Transient Sheets API error succeeds on retry via `call_with_retry`.
- **Phase 2 Tests**:
  - `test_validate_zero_vat_no_recalc_warning`: Legitimate 0%-VAT invoice (`gross == net`, `tax == 0`) passes without logging `"Recalculating net amount"`.
  - `test_validate_math_failure_exits_code_3`: Math and VAT consistency failures exit with code `3`.
  - `test_reextract_invoice_sync_success`: Synchronous correction sends previous JSON + validation error, returns corrected `InvoiceData`, and preserves `gdrive_link`.
  - `test_reextract_invoice_sync_bounded_thinking_and_retries`: Verifies `reextract_invoice_sync` passes `thinking_config`, uses `GEMINI_RETRY_TIMEOUT_SECONDS`, and retries at most once (`call_count == 2` on persistent `504`).
  - `test_process_validation_retry_recovers_invoice`: First `validate_run` exits `3`, `reextract_invoice_sync` fixes the JSON, second `validate_run` succeeds, and the invoice completes `record` and archiving.
- **Phase 3 Tests**:
  - `test_ingest_batch_submits_single_job_for_multiple_invoices`: 3 invoices produce 1 `files.upload` and 1 `batches.create` call with a 3-line keyed JSONL; all 3 JSONs are written and GDrive folder ID is queried once.
  - `test_ingest_batch_partial_success_isolates_failures`: If 1 of 3 items in a batch response has an error, the other 2 succeed cleanly.
  - `test_ingest_polling_handles_cancelled_and_expired`: `JOB_STATE_CANCELLED` (double `L`) and `JOB_STATE_EXPIRED` terminate immediately with exit code `1` instead of looping forever.
  - `test_ingest_polling_timeout`: Exceeding `GEMINI_BATCH_TIMEOUT_SECONDS` exits cleanly with code `1`.
  - `test_gdrive_lookup_escapes_quotes_and_retries`: Filename with apostrophe (`O'Reilly_2026.pdf`) escapes `'` in Drive query and retries on transient errors.
  - `test_build_retry_thinking_config_helium_uses_thinking_level`: Verifies `gemini-helium` (and `gemini-4-*`, `gemini-3*`, `gemini-flash-latest`) use `thinking_level=LOW`, while legacy `gemini-2.5-flash` uses `thinking_budget=1024`.
  - `test_check_ai_model_status_helium_up_to_date`: Current catalog with `gemini-helium` logs `INFO` and emits no deprecation/upgrade warning.
  - `test_check_ai_model_status_warns_on_deprecated_metadata`: Model metadata containing deprecation/retirement notice logs a `WARNING`.
  - `test_check_ai_model_status_warns_on_newer_successor_in_catalog`: New successor model (e.g., `gemini-lithium` or `gemini-5-flash`) appearing in `client.models.list()` logs a `WARNING` recommending upgrade review.
  - `test_check_ai_model_status_error_is_non_blocking`: API failure during model check is swallowed safely without raising.
- **Phase 4 Tests**:
  - `test_validate_bank_match_umlaut_normalization`: Vendor `"ÖBB-Personenverkehr AG"` matches bank row `"OEBB Personenverkehr"` and `"Ströck"` matches `"Stroeck"`.
  - `test_validate_bank_match_referenz_and_payment_reference`: Matches invoice via `payment_reference` found in bank `Referenz` column as a structured match.
  - `test_validate_bank_ignores_positive_credit_rows`: Positive incoming payment (`+120.0`) is ignored and does not match a `120.0` outgoing invoice.
  - `test_validate_bank_missing_optional_columns_safe`: Bank statement missing `Nachricht` / `Referenz` does not accidentally read `row[-1]` (`Zahlungs-ID`).
