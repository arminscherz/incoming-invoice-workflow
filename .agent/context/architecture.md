---
name: architecture-guidelines
description: "Rules for maintaining and developing the incoming invoice workflow"
activation: always_on
---

# Incoming Invoice Workflow Architecture Guidelines

This document outlines the architectural principles, design patterns, and coding standards for the 'ii-workflow' (incoming-invoice-workflow) project MVP (up to 20 invoices per batch). All developments must adhere to these rules to ensure maintainability, reliability, and the integrity of the data pipeline.

## 1. Core Philosophy: The Modular CLI Pipeline

The system is built as a set of loose-coupled CLI tools that can be chained together or orchestrated independently.

### 1.1 Invocation and Output

Every core functional command (`ingest`, `validate`, `record`) **MUST** be capable of receiving input and producing clean output.

- **Batch Processing:** Tools should process a batch of files at once. `ingest` submits files to the LLM in batch mode and polls for the results.
- **State Management:** Intermediate state is managed via text files (e.g., intermediate JSON files in the workspace). No database is used for the MVP.
- **Side Effects:** All logs, status messages, progress bars, and errors **MUST** be printed to `stderr` or written to log files.

### 1.2 Separation of Concerns

Functionality is divided into distinct phases. Do not mix these responsibilities in a single command unless it is an explicit "Orchestrator".

1. **Ingest (`ingest`):**
    - **Goal:** Ingest invoices.
    - **Inputs:**
        - File path to one invoice file (e.g. PDF, PNG)
    - **Tech:** batch llm (Gemini API with polling), Pydantic schemas for invoice data structure
    - **Outputs:**
        - File path to the extracted invoice data as intermediate JSON files.
2. **Validate (`validate`):**
    - **Goal:** Validate extracted data.
    - **Inputs:**
        - File path to the extracted invoice data as intermediate JSON files.
        - File path to a bank account data file (.xslx) for lookup of payments
    - **Tech:** Calculation, schema validation, regex, error flagging (moves failed files to ERROR_DIR).
    - **Output:**
        - File path to validated JSON invoice files.
3. **Record (`record`):**
    - **Goal:** Write data to CSV and generate hybrid ZUGFeRD/Factur-X PDF/A-3 files after checking for duplicates.
    - **Inputs:**
        - File path to the validated invoice data as JSON files.
        - File path to the CSV file for data export
        - File path to the folder for invoice archiving
    - **Tech:** CSV standard library, `factur-x`, Google Sheets API (for duplicate lookups).
    - **Output:** Path to updated CSV. Atomically generates/validates the ZUGFeRD PDF before appending to CSV (using a synthetic Seller ID fallback if `vendor_vat_id` is absent). If a duplicate is found in the local CSV or the 'Ausgaben' sheet tab, it skips writing and exits with `0`.
4. **Orchestration (`process`):**
    - **Goal:** Combine steps 1-3 for multiple invoices (up to 20).
    - **Logic:**
        - Check the INGEST folder for invoice files
        - Submit all discovered invoices in a single combined Gemini batch job (`ingest_batch`), then execute 'Validate' (with a 1-shot synchronous Gemini retry on validation exit code `3`) and 'Record' per invoice.
        - Move successfully processed files to the ARCHIVE_DIR

## 2. Technology Stack Standards

- **Language:** Python 3.14+, setup with a virtual environment (at subdirectory venv), activate it with `source venv/bin/activate` before running any commands.
- **CLI Framework:** `typer` (with `Annotated` types)
- **Data Validation:** `pydantic` (integrates natively with Gemini structured output)
- **CSV processing:** `csv` standard library (pandas is not needed for CSVs).
- **Excel processing:** `openpyxl` library to read `.xlsx` bank account data files.
- **Google Sheets / Drive:** Google API Python Client (`google-api-python-client`, `google-auth`) supporting Service Account credentials located in the working directory (`service_account.json` or `GDRIVE_SERVICE_ACCOUNT_JSON`) for permanent, headless access, with OAuth 2.0 user credentials as fallback (`spreadsheets.readonly` and `drive.readonly` scopes) for live duplicate checks and file linking.
- **AI/LLM:** Google Gemini API (genai SDK). The API is called in batch mode with an exponential backoff retry mechanism (including random jitter) for all API interactions to ensure high ingestion resilience.
- **Logging:** `loguru` or `rich` for structured logging.

## 3. Directory Structure & Modules

- `ii_workflow/main.py`: **Only** CLI entry points and orchestration logic. Keep business logic out of here.
- `ii_workflow/ingest.py`: Ingest invoices via LLM batch processing.
- `ii_workflow/validate.py`: Validate extracted data.
- `ii_workflow/record.py`: Write data to CSV.

## 4. Error Handling & Exit Codes

CLI commands must return meaningful exit codes to allow orchestration scripts to react appropriately.

| Code | Meaning | Use Case |
| :--- | :--- | :--- |
| `0` | Success | Operation completed successfully. |
| `1` | Error | Critical failure (exception, network down, FS error). |
| `2` | Skipped | Valid execution but no data found. |
| `3` | Validation Error | Extraction failed or data is invalid. |

**Implementation:**
Use `raise typer.Exit(code=N)`.
Invoices triggering non-zero exits should be logged clearly and moved to `ERROR_DIR` for manual review.

## 5. Coding Standards

- **Type Hinting:** All functions must have Python type hints.
- **Path Handling:** Use `pathlib.Path` instead of `os.path` strings where possible.
- **Environment Variables:** Access secrets and config via `os.getenv` or `dotenv`. Do **not** hardcode API keys. The consolidated spreadsheet ID is loaded via `GOOGLE_SPREADSHEET_ID`.
- **Logging:** Always use the central logging mechanism. Provide clear error logs as notifications are out of scope for the MVP.
- **Idempotency:** Ensure that commands can be re-run safely without duplicating data by checking both the local `invoices_record.csv` and the Google Sheet `'Ausgaben'` tab (cached per batch) before recording.
- **Enhanced Bank Statement Matching Heuristics:** Matches normalize umlauts, filter out incoming credits, and prioritize structured references (`invoice_number` / `payment_reference` matched across `Referenz`, `Bezeichnung`, and `Nachricht`) over exact/partial vendor keywords, logging warnings if multiple candidates match.
- **Soft Warning Design:** If implausible values are extracted (e.g. non-zero values for 0% VAT), they are kept as extracted, logging a soft warning. Downstream math checks automatically determine whether the overall invoice is mathematically consistent (warning and failing validation instead of silently overriding values).

## 6. Test driven development

- **MOC concept**: Create a Mini Orange Concept (MOC) for each new feature. The MOC will be a markdown file that describes the feature and how it should be implemented. This MOC will be used to generate the test cases and the implementation code.
- Use `pytest` for unit, integration and functional testing.
- all external dependencies (LLM, Filesystem) should be mocked using `pytest` and `pytest-mock`.
- The tests must not leave any intermediate files (JSON or scanned image files) behind in the filesystem. These files are only expected to be written during the real run of the commands. The test files should be cleaned up after the test run.
