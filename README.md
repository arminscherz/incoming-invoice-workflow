# Incoming Invoice Workflow

Automate the reception, analysis, and accounting of incoming invoices & payment receipts with ease. This project provides a robust, modular CLI pipeline designed for processing batches of invoices using AI/OCR capabilities (e.g. Google Gemini).

## 🚀 Overview

The **Incoming Invoice Workflow** (ii-workflow) streamlines the transition from raw invoice & payment receipt files (e.g. PDFs, PNGs) to structured, validated accounting records. It leverages a modular architecture to ingest data, validate it against bank records, and archive the results.

### Key Features

- **AI-Powered Extraction:** Uses Google Gemini to extract structured JSON data from scanned invoices & payment receipts (including additional fields like vendor and customer VAT IDs, addresses, and payment references). Uses resilient exponential backoff retry logic.
- **Resilient Image & Drive Integration:** Automatically converts raw images (PNG, JPG, JPEG) to PDF using Pillow. Automatically polls Google Drive to retrieve the synchronized file link.
- **Robust Validation & Math Checks:** Implements Pydantic schemas for data integrity. Features a modern "Soft Warning" design for 0% VAT validation to alert on inconsistencies while letting math validation checks catch issues.
- **Enhanced Payment Verification:** Scans `.xlsx` bank statement data to identify paid invoices. Prioritizes structured invoice/reference number matching and logs warnings for multiple matches.
- **ZUGFeRD/Factur-X Hybrid PDF/A-3 Compliance**: Embeds document-level booking XML data into archived PDF invoices using `facturx` to produce standard hybrid PDF/A-3 files.
- **Google Sheets Duplicate Prevention:** Performs live lookups against a consolidated Google Sheets `'Ausgaben'` tab (spreadsheet ID configurable in `.env`) to prevent double-recording.
- **Modular CLI:** Each step (`ingest`, `validate`, `record`) can be run independently or via the main orchestrator.
- **TDD Backed:** Developed using Mini Orange Concepts (MOCs) and comprehensive `pytest` suites.

## 🏗 Architecture

The workflow follows a 3-step pipeline:

1. **Ingest:** Scans the `INGEST_DIR` for invoices and uses Gemini LLM to generate intermediate JSON data in `INGESTED_DIR`.
2. **Validate:** Validates extracted data from `INGESTED_DIR`, performs bank account lookups, and saves the result to `VALIDATED_DIR`.
3. **Record:** Appends validated data from `VALIDATED_DIR` to a master CSV and moves files to the `ARCHIVE_DIR`.

Failures at any stage are moved to the `ERROR_DIR` for manual review, ensuring no invoice is lost.

## 🛠 Tech Stack

- **Language:** Python 3.11+
- **CLI:** [Typer](https://typer.tiangolo.com/)
- **Data Validation:** [Pydantic v2](https://docs.pydantic.dev/)
- **AI/LLM:** Google Gemini API (`google-genai`)
- **Google Integrations:** `google-api-python-client`, `google-auth-oauthlib`
- **PDF & Image Processing:** `Pillow`, `facturx`
- **Excel/CSV:** `openpyxl`, `csv` (standard library)
- **Logging:** `loguru`

## ⚙️ Setup & Installation

### Prerequisites

- Python 3.11 or higher.
- A Google Gemini API Key.

### Installation

1. **Clone the repository:**

    ```bash
    git clone https://github.com/arminscherz/incoming-invoice-workflow.git
    cd incoming-invoice-workflow
    ```

2. **Create and activate a virtual environment:**

    ```bash
    python -m venv venv
    source venv/bin/activate  # On Windows: venv\Scripts\activate
    ```

3. **Install dependencies:**

    ```bash
    pip install -r requirements.txt
    ```

### Configuration

Create a `.env` file in the root directory based on the project requirements:

```env
# Gemini API Configuration
GEMINI_API_KEY=your_gemini_api_key_here

# Google Drive & Sheets Integration
GOOGLE_SPREADSHEET_ID=your_consolidated_google_spreadsheet_id_here

# Option A: Google Cloud Service Account (Recommended for permanent, non-expiring access)
# Place 'service_account.json' directly in your working directory (where ii-process is executed)
# to keep credentials separate from the git repository.
GDRIVE_SERVICE_ACCOUNT_JSON=service_account.json

# Option B: Google OAuth 2.0 User Credentials (Fallback)
# Note: token.json will also be saved in and read from the working directory.
# If using OAuth, set the GCP OAuth Consent Screen to "In production" to prevent 7-day expiration.
# Note on GCP "Agentic" setting (is_agentic): Google Workspace REST APIs (Drive API v3, Sheets API v4)
# used by this project do not require the "is_agentic" setting. The agentic classification in the GCP Console
# is only required if calling Workspace Model Context Protocol (MCP) servers.
GDRIVE_OAUTH_CLIENT_ID=your_google_oauth_client_id_here
GDRIVE_OAUTH_CLIENT_KEY=your_google_oauth_client_secret_here
GDRIVE_TOKEN_JSON=token.json

# Directory Configuration
INGEST_DIR=the directory (relative to shell's working directory) where scanned invoice / payment receipt files are expected
INGESTED_DIR=The directory (relative to shell's working directory) where the extracted, structured data from LLM (JSON) is stored
VALIDATED_DIR=The directory (relative to shell's working directory) where the validated data (JSON) is stored
ARCHIVE_DIR=the archive directory (relative to shell's working directory) for processed files 
SCAN_ARCHIVE_DIR=the archive directory (relative to shell's working directory) for processed scan-files (e.g. PDFS, PNGs)
JSON_ARCHIVE_DIR=the archive directory (relative to shell's working directory) for processed strctured files (JSON)
ERROR_DIR=the directory (relative to shell's working directory) where files are moved, that could not be processed

# Record Configuration (Semicolon separated JSON keys)
RESULT_COLUMNS=Columns for the CSV-Output-File (Semicolon separated)
```

#### 🔑 Google Service Account Setup (Recommended)

To achieve permanent, non-expiring permissions without recurring browser prompts or token expirations:

1. **Enable Google APIs in Google Cloud Console:**
   - Go to the [Google Cloud Console](https://console.cloud.google.com/) and select your project.
   - Go to **APIs & Services** > **Library**.
   - Ensure both **Google Drive API** and **Google Sheets API** are enabled.

2. **Create the Service Account:**
   - Navigate to **IAM & Admin** > **Service Accounts**.
   - Click **Create Service Account** (e.g. name: `invoice-processor`).
   - Click **Create and Continue**, then click **Done** (no broad project IAM roles are needed).
   - Copy the generated **Service Account Email** (e.g. `invoice-processor@<project-id>.iam.gserviceaccount.com`).

3. **Generate & Download JSON Key:**
   - Click on the created service account in the list.
   - Go to the **Keys** tab > click **Add Key** > **Create new key**.
   - Choose **JSON** and download the file.
   - Rename/save this file as `service_account.json` directly in your **working directory** (the directory where `ii-process` is executed, e.g. `.../Eingangsrechnungen/service_account.json`).
   - *Security Note:* Keeping `service_account.json` in your working directory keeps credentials isolated from the git source code repository.

4. **Share Google Sheet & Drive Folder with the Service Account Email:**
   - **Google Sheet (`GOOGLE_SPREADSHEET_ID`):** Open your consolidated Google Sheet, click **Share**, and grant **Viewer** (or **Editor**) access to your service account email. This enables duplicate checking against the `Ausgaben` tab.
   - **Google Drive Invoice Folder (`INGEST_DIR` / `Eingang`):** In Google Drive, locate your incoming invoices folder, click **Share**, and grant **Viewer** access to your service account email. This enables the workflow to look up files and generate `webViewLink`s.

## 📖 Usage

The workflow can be executed as a full process or in individual steps.

### activate virtual environment

source venv/bin/activate  # On Windows: venv\Scripts\activate

### Main Orchestrator

Process all invoices in the ingest directory. It automatically chains `ingest`, `validate`, and `record` for each file.

```bash
python -m ii_workflow.main process [--bank_statement PATH] [--result_csv FILENAME]
```

- **Auto-detection:** If no `--bank_statement` is provided, it automatically scans `INGEST_DIR` for `.xlsx` files and picks the newest one.
- **Archiving:** Successful runs move scans to `SCAN_ARCHIVE_DIR` and JSONs to `JSON_ARCHIVE_DIR`. Failures move the scan file to `ERROR_DIR`.

### Individual Steps

For fine-grained control:

- **Ingest Invoices:**

  ```bash
  source venv/bin/activate
  python -m ii_workflow.main ingest [PATH_TO_INVOICE]
  ```

  *Note: The command prints the absolute path of the generated result file to stdout. (for piping to other tools)*

- **Validate Data:**

  ```bash
  source venv/bin/activate
  python -m ii_workflow.main validate [PATH_TO_JSON] --bank_statement [PATH_TO_BANK_STATEMENT]
  ```

  *Note: The `--bank_statement` is optional. If paths are not fully qualified, the JSON is resolved relative to `INGESTED_DIR` and the bank statement relative to `INGEST_DIR`. The command prints the absolute path of the generated result file to stdout.*

- **Record Results:**

  ```bash
  source venv/bin/activate
  python -m ii_workflow.main record [PATH_TO_JSON] --result_csv [PATH_TO_RESULT_CSV_FILE] [--scan_file PATH] [--scan_archive_dir DIR]
  ```

  *Note: If `--scan_file` and `--scan_archive_dir` are provided, the CLI will embed Factur-X/ZUGFeRD BASIC WL compliant XML metadata into the scanned PDF (converting raw images if necessary) and save the resulting hybrid PDF/A-3 to the archive directory.*

## 📂 Project Structure

```text
.
├── .agent/              # Agent context and MOCs
├── ii_workflow/         # Main package
│   ├── ingest.py        # LLM extraction logic
│   ├── validate.py      # Validation & Bank lookup
│   ├── record.py        # CSV writing & Archiving
│   ├── models.py        # Pydantic schemas
│   └── main.py          # CLI entry point
├── tests/               # Pytest suite
├── requirements.txt     # Dependencies
└── README.md            # This file
```

## 🧪 Testing

The project uses `pytest` for automated testing.

Run all tests:

```bash
pytest
```

## 📄 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.
