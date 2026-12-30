import os
import json
import time
import base64
import tempfile
import random
from datetime import datetime
from pathlib import Path
import typer
from loguru import logger
from google.genai import Client, types
from google.oauth2.credentials import Credentials
from google.oauth2 import service_account
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from .models import InvoiceData

SUCCESS_JOB_STATES = {
    "JOB_STATE_SUCCEEDED",
    "SUCCEEDED",
    "COMPLETED",
    "JOB_STATE_PARTIALLY_SUCCEEDED",
    "PARTIALLY_SUCCEEDED",
}

FAILURE_JOB_STATES = {
    "JOB_STATE_FAILED",
    "FAILED",
    "JOB_STATE_CANCELLED",
    "CANCELLED",
    "JOB_STATE_CANCELED",
    "CANCELED",
    "JOB_STATE_EXPIRED",
    "EXPIRED",
}

EXTRACTION_SYSTEM_INSTRUCTION = (
    "You are an expert at extracting structured data from invoices and receipts. "
    "Note that the scanned image may contain both the invoice and a separate payment receipt. "
    "If the total amounts differ between the invoice and the receipt, this is often due to tips. "
    "In such cases, prioritize the total amount listed on the invoice for the total_invoice_amount_* fields. "
    "Use the tip_amount field for the tip and total_payment_amount_gross for the receipt total. "
    "Extract the individual net amounts and tax amounts corresponding to each Austrian VAT level (0%, 10%, 13%, 20%). "
    "Verify arithmetic consistency before answering: "
    "net_amount_0_percent_VAT + net_amount_10_percent_VAT + net_amount_13_percent_VAT + net_amount_20_percent_VAT must equal total_invoice_amount_net; "
    "tax_amount_0_percent_VAT + tax_amount_10_percent_VAT + tax_amount_13_percent_VAT + tax_amount_20_percent_VAT must equal total_invoice_amount_tax; "
    "total_invoice_amount_net + total_invoice_amount_tax must equal total_invoice_amount_gross; "
    "and each tax_amount_X_percent_VAT must match net_amount_X_percent_VAT * (X / 100) within 0.02. "
    "Carefully extract the vendor VAT ID (UID number, e.g., ATU12345678, DE123456789) as vendor_vat_id, "
    "including checking receipt footers, headers, and small print (omit if truly absent; do not include labels like 'UID:'). "
    "Also extract customer_vat_id, customer_name, and the vendor's address street, zip code, city, and 2-letter ISO country code (e.g., AT, DE). "
    "Extract any structured payment reference (Zahlungsreferenz, Verwendungszweck, or ISO 11649 RF reference) in payment_reference. "
    "Use the provided filename and current date as a sanity hint if printed digits on faded receipts (such as the year) are ambiguous."
)


def call_with_retry(func, *args, max_retries=3, initial_delay=5, multiplier=2, **kwargs):
    """
    Executes a function with retry logic and exponential backoff + jitter.
    """
    for attempt in range(max_retries + 1):
        try:
            return func(*args, **kwargs)
        except (StopIteration, typer.Exit, KeyboardInterrupt):
            raise
        except Exception as e:
            if attempt < max_retries:
                delay = initial_delay * (multiplier ** attempt)
                delay_with_jitter = delay + random.uniform(0, min(5, delay * 0.1))
                logger.warning(
                    f"API call {func.__name__ if hasattr(func, '__name__') else 'API'} failed "
                    f"(attempt {attempt + 1}/{max_retries + 1}): {e}. Retrying in {delay_with_jitter:.2f}s..."
                )
                time.sleep(delay_with_jitter)
            else:
                logger.error(f"API call failed after {max_retries + 1} attempts: {e}")
                raise


def _create_genai_client(api_key: str) -> Client:
    """Creates a Google GenAI Client with configured HTTP timeout."""
    timeout_sec = int(os.getenv("GEMINI_HTTP_TIMEOUT_SECONDS", "120"))
    http_options = types.HttpOptions(timeout=timeout_sec * 1000)
    return Client(api_key=api_key, http_options=http_options)


def _normalize_job_state(state) -> str:
    """Normalizes a Gemini JobState enum or string to an uppercase canonical name."""
    state_str = str(state).strip().upper()
    if "." in state_str:
        state_str = state_str.rsplit(".", 1)[-1]
    return state_str


def _escape_drive_query(value: str) -> str:
    """Escapes backslashes and single quotes for Google Drive API search queries."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def resolve_working_path(path_str: str | None, default_filename: str) -> Path | None:
    """
    Resolves a file path relative to the working directory (WORK_DIR or cwd).
    Returns existing Path if found, or expected Path in work_dir if path_str was explicitly specified.
    """
    work_dir = Path(os.getenv("WORK_DIR", ".")).resolve()
    target = path_str or default_filename
    p = Path(target)

    if p.is_absolute():
        return p if p.exists() else None

    candidate_work = (work_dir / p).resolve()
    if candidate_work.exists():
        return candidate_work

    candidate_cwd = (Path.cwd() / p).resolve()
    if candidate_cwd.exists():
        return candidate_cwd

    if path_str:
        return candidate_work

    return None


def get_token_path(token_env_var: str | None, default_filename: str = "token.json") -> Path:
    """
    Resolves token.json path relative to the working directory (WORK_DIR or cwd).
    """
    work_dir = Path(os.getenv("WORK_DIR", ".")).resolve()
    target = token_env_var or default_filename
    p = Path(target)
    if p.is_absolute():
        return p
    candidate_work = (work_dir / p).resolve()
    if candidate_work.exists():
        return candidate_work
    candidate_cwd = (Path.cwd() / p).resolve()
    if candidate_cwd.exists():
        return candidate_cwd
    return candidate_work


def get_google_credentials():
    """Gets and returns Google credentials (supports Service Account and OAuth2)."""
    scopes = [
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/drive.metadata.readonly",
        "https://www.googleapis.com/auth/spreadsheets.readonly",
    ]

    service_account_env = os.getenv("GDRIVE_SERVICE_ACCOUNT_JSON") or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    sa_path = resolve_working_path(service_account_env, "service_account.json")

    if sa_path and sa_path.exists():
        try:
            logger.info(f"Using Google Service Account credentials from: {sa_path}")
            return service_account.Credentials.from_service_account_file(str(sa_path), scopes=scopes)
        except Exception as e:
            logger.error(f"Failed to load Service Account credentials from {sa_path}: {e}")

    client_id = os.getenv("GDRIVE_OAUTH_CLIENT_ID")
    client_secret = os.getenv("GDRIVE_OAUTH_CLIENT_KEY")
    token_path = get_token_path(os.getenv("GDRIVE_TOKEN_JSON"), "token.json")

    if not client_id or not client_secret:
        logger.warning("GDRIVE_OAUTH_CLIENT_ID or GDRIVE_OAUTH_CLIENT_KEY not found. Google OAuth lookup will be skipped.")
        return None

    creds = None

    if token_path.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(token_path), scopes)
        except Exception as e:
            logger.warning(f"Could not load credentials from {token_path}: {e}")
            creds = None

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                with open(token_path, "w") as token:
                    token.write(creds.to_json())
                logger.info(f"Successfully refreshed and saved GDrive token to {token_path}")
            except Exception as e:
                logger.error(
                    f"Failed to refresh GDrive token: {e}. "
                    "Note: If your Google Cloud OAuth consent screen is in 'Testing' mode, "
                    "refresh tokens expire after 7 days. Switch publishing status to 'In production' "
                    "or configure a Service Account (service_account.json in working directory) for permanent access."
                )
                creds = None

        if not creds:
            client_config = {
                "installed": {
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
                    "redirect_uris": ["http://localhost"],
                }
            }
            try:
                flow = InstalledAppFlow.from_client_config(client_config, scopes)
                creds = flow.run_local_server(port=0)
                with open(token_path, "w") as token:
                    token.write(creds.to_json())
            except Exception as e:
                logger.error(f"Failed to perform GDrive OAuth flow: {e}")
                return None
    return creds


def get_gdrive_service():
    """Builds and returns a Google Drive service using OAuth or Service Account."""
    creds = get_google_credentials()
    if not creds:
        return None
    try:
        return build("drive", "v3", credentials=creds)
    except Exception as e:
        logger.error(f"Failed to build GDrive service: {e}")
        return None


def get_gdrive_folder_id(service, folder_name: str) -> str | None:
    """Searches for a folder by name on Google Drive and returns its ID."""
    if not service:
        return None
    try:
        safe_folder = _escape_drive_query(folder_name)
        query = f"name = '{safe_folder}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        request = service.files().list(
            q=query,
            spaces="drive",
            fields="files(id, name)",
            pageSize=1,
        )
        results = call_with_retry(request.execute)
        files = results.get("files", [])
        if files:
            return files[0].get("id")
        return None
    except Exception as e:
        logger.warning(f"Error looking up Google Drive folder '{folder_name}': {e}")
        return None


def get_gdrive_link(
    service,
    filename: str,
    max_retries: int = 12,
    delay: int = 5,
    folder_id: str | None = None,
) -> str | None:
    """Searches for a file by name on Google Drive and returns its webViewLink with polling/timeout."""
    if not service:
        return None

    try:
        folder_name = os.getenv("INGEST_DIR", "ingest")
        resolved_folder_id = folder_id if folder_id is not None else get_gdrive_folder_id(service, folder_name)

        safe_filename = _escape_drive_query(filename)
        query = f"name = '{safe_filename}' and trashed = false"
        if resolved_folder_id:
            query += f" and '{resolved_folder_id}' in parents"
            logger.info(f"Searching for '{filename}' in GDrive folder '{folder_name}' ({resolved_folder_id})")
        else:
            logger.warning(f"Could not find GDrive folder '{folder_name}'. Searching globally for '{filename}'.")

        for attempt in range(max_retries):
            request = service.files().list(
                q=query,
                spaces="drive",
                fields="files(id, name, webViewLink)",
                pageSize=1,
            )
            results = call_with_retry(request.execute)

            files = results.get("files", [])
            if files:
                link = files[0].get("webViewLink")
                logger.info(f"GDrive link found for '{filename}': {link} (attempt {attempt + 1})")
                return link

            logger.info(
                f"File '{filename}' not found on Google Drive yet. "
                f"Waiting {delay}s for sync (attempt {attempt + 1}/{max_retries})..."
            )
            time.sleep(delay)

        logger.warning(f"File '{filename}' not found on Google Drive after {max_retries * delay}s.")
        return None
    except Exception as e:
        logger.warning(f"Error looking up Google Drive link for '{filename}': {e}")
        return None


def clean_schema(schema: dict) -> dict:
    """Cleans a Pydantic JSON schema to be compatible with Gemini REST API Schema."""
    cleaned = {}
    for k, v in schema.items():
        if k in ("title", "default", "anyOf", "$defs"):
            continue
        if isinstance(v, dict):
            cleaned[k] = clean_schema(v)
        elif isinstance(v, list):
            cleaned[k] = [clean_schema(item) if isinstance(item, dict) else item for item in v]
        else:
            cleaned[k] = v

    if "anyOf" in schema:
        types_list = [t.get("type") for t in schema["anyOf"] if isinstance(t, dict) and "type" in t]
        if "null" in types_list:
            cleaned["nullable"] = True
            other_types = [t for t in types_list if t != "null"]
            if other_types:
                cleaned["type"] = other_types[0]

    if "type" in cleaned and isinstance(cleaned["type"], str):
        cleaned["type"] = cleaned["type"].upper()

    return cleaned


def _prepare_pdf_file(invoice_file: Path) -> Path:
    """
    Validates file format and converts supported image inputs (.png, .jpg, .jpeg) to PDF.
    Raises ValueError on unsupported format or conversion failure.
    """
    extension = invoice_file.suffix.lower()
    if extension in [".png", ".jpg", ".jpeg"]:
        from PIL import Image
        logger.info(f"Converting image {invoice_file.name} to PDF during Ingest step...")
        pdf_path = invoice_file.with_suffix(".pdf")
        with Image.open(invoice_file) as img:
            img_rgb = img.convert("RGB")
            img_rgb.save(pdf_path, "PDF")
        invoice_file.unlink()
        logger.info(f"Successfully converted image to PDF and deleted original {invoice_file.name}")
        return pdf_path

    if extension == ".pdf":
        return invoice_file

    raise ValueError(f"Unsupported file format: {extension}")


def _build_extraction_request(invoice_file: Path, schema_dict: dict) -> dict:
    """Builds a keyed JSONL batch request payload for a single PDF invoice."""
    with open(invoice_file, "rb") as f:
        encoded_pdf = base64.b64encode(f.read()).decode("utf-8")

    context_hint = f"Filename: {invoice_file.name}\nCurrent date: {datetime.now().strftime('%Y-%m-%d')}"

    return {
        "key": invoice_file.name,
        "request": {
            "systemInstruction": {
                "parts": [{"text": EXTRACTION_SYSTEM_INSTRUCTION}]
            },
            "contents": [
                {
                    "parts": [
                        {"text": context_hint},
                        {
                            "inlineData": {
                                "mimeType": "application/pdf",
                                "data": encoded_pdf,
                            }
                        },
                    ]
                }
            ],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": schema_dict,
            },
        },
    }


def _poll_batch_job(client: Client, job_name: str):
    """
    Polls a Gemini Batch Job until it reaches a terminal state or exceeds GEMINI_BATCH_TIMEOUT_SECONDS.
    Raises typer.Exit(code=1) on terminal failure or timeout.
    """
    timeout_seconds = float(os.getenv("GEMINI_BATCH_TIMEOUT_SECONDS", "3600"))
    start_time = time.monotonic()

    while True:
        job_status = call_with_retry(client.batches.get, name=job_name)
        state = _normalize_job_state(job_status.state)
        logger.info(f"Job state: {job_status.state}")

        if state in SUCCESS_JOB_STATES:
            if "PARTIALLY" in state:
                logger.warning(f"Batch job {job_name} finished with partial success ({state}). Checking individual items.")
            return job_status

        if state in FAILURE_JOB_STATES:
            logger.error(f"Batch job failed with state: {job_status.state}")
            raise typer.Exit(code=1)

        elapsed = time.monotonic() - start_time
        if elapsed > timeout_seconds:
            logger.error(f"Batch job {job_name} timed out after {elapsed:.0f}s (limit: {timeout_seconds:.0f}s).")
            raise typer.Exit(code=1)

        time.sleep(30)


def _parse_batch_results_keyed(client: Client, job) -> tuple[dict[str, InvoiceData | Exception], list[InvoiceData | Exception]]:
    """
    Downloads and parses results from a completed batch job.
    Returns both a key-indexed map (for multi-invoice batches) and an ordered list (for positional fallback).
    """
    output_file_name = None
    if hasattr(job, "dest") and job.dest and job.dest.file_name:
        output_file_name = job.dest.file_name

    keyed_results: dict[str, InvoiceData | Exception] = {}
    ordered_results: list[InvoiceData | Exception] = []

    if not output_file_name:
        return keyed_results, ordered_results

    content_bytes = call_with_retry(client.files.download, file=output_file_name)
    for line in content_bytes.decode("utf-8").splitlines():
        if not line.strip():
            continue
        resp_json = json.loads(line)
        key = resp_json.get("key")

        item_result: InvoiceData | Exception
        try:
            if resp_json.get("error"):
                item_result = RuntimeError(f"Gemini batch item error: {resp_json['error']}")
            elif "response" in resp_json:
                candidates = resp_json["response"].get("candidates", [])
                if not candidates:
                    item_result = RuntimeError("No candidates returned in batch item response.")
                else:
                    text = candidates[0]["content"]["parts"][0]["text"]
                    data_dict = json.loads(text)
                    item_result = InvoiceData.model_validate(data_dict)
            else:
                item_result = RuntimeError(f"Unexpected batch item response format: {list(resp_json.keys())}")
        except Exception as e:
            item_result = e

        ordered_results.append(item_result)
        if key:
            keyed_results[str(key)] = item_result

    return keyed_results, ordered_results


def download_batch_results(client: Client, job) -> list[InvoiceData]:
    """
    Helper to download and parse results from a completed batch job using the Files API.
    """
    _, ordered = _parse_batch_results_keyed(client, job)
    return [item for item in ordered if isinstance(item, InvoiceData)]


def ingest_batch(invoice_paths: list[Path], ingested_dir: Path) -> list[dict]:
    """
    Submits multiple invoices in a single combined Gemini Batch Job (one keyed JSONL request),
    polls once, resolves Google Drive links with a cached folder ID, and writes per-invoice JSONs.

    Returns a list of dicts: [{"scan_file": Path, "json_path": Path | None, "error": str | None}, ...]
    """
    ingested_dir.mkdir(parents=True, exist_ok=True)
    if not invoice_paths:
        return []

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        logger.error("GEMINI_API_KEY not found in environment.")
        return [{"scan_file": p, "json_path": None, "error": "GEMINI_API_KEY not found"} for p in invoice_paths]

    # Step 1: Prepare / convert files to PDF
    prepared_entries: list[dict] = []
    valid_pdfs: list[Path] = []
    for orig_path in invoice_paths:
        if not orig_path.exists():
            logger.error(f"Invoice file not found: {orig_path}")
            prepared_entries.append({"scan_file": orig_path, "json_path": None, "error": "File not found"})
            continue
        try:
            pdf_path = _prepare_pdf_file(orig_path)
            prepared_entries.append({"scan_file": pdf_path, "json_path": None, "error": None})
            valid_pdfs.append(pdf_path)
        except Exception as e:
            logger.error(f"Failed to prepare {orig_path.name} for ingest: {e}")
            prepared_entries.append({"scan_file": orig_path, "json_path": None, "error": str(e)})

    if not valid_pdfs:
        return prepared_entries

    schema_dict = clean_schema(InvoiceData.model_json_schema())
    temp_jsonl_path: str | None = None

    try:
        client = _create_genai_client(api_key)
        logger.info(f"Submitting batch of {len(valid_pdfs)} invoice(s) in a single Gemini Batch Job...")

        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as temp_jsonl:
            for pdf_path in valid_pdfs:
                req = _build_extraction_request(pdf_path, schema_dict)
                temp_jsonl.write(json.dumps(req) + "\n")
            temp_jsonl_path = temp_jsonl.name

        uploaded_file = call_with_retry(
            client.files.upload,
            file=temp_jsonl_path,
            config={"mime_type": "application/jsonl"},
        )
        logger.info(f"Uploaded batch request file: {uploaded_file.name}")

        ai_model = os.getenv("AI_MODEL", "gemini-flash-latest")
        job = call_with_retry(
            client.batches.create,
            model=ai_model,
            src=uploaded_file.name,
        )
        logger.info(f"Batch job created: {job.name}")

        job_status = _poll_batch_job(client, job.name)
        keyed_results, ordered_results = _parse_batch_results_keyed(client, job_status)

        # Cache Google Drive service & folder ID once for the whole batch
        gdrive_service = None
        gdrive_folder_id = None
        try:
            gdrive_service = get_gdrive_service()
            if gdrive_service:
                folder_name = os.getenv("INGEST_DIR", "ingest")
                gdrive_folder_id = get_gdrive_folder_id(gdrive_service, folder_name)
        except Exception as e:
            logger.warning(f"Failed to initialize Google Drive service for batch: {e}")

        valid_idx = 0
        for entry in prepared_entries:
            if entry["error"] is not None:
                continue

            pdf_path = entry["scan_file"]
            item_res = keyed_results.get(pdf_path.name)
            if item_res is None and valid_idx < len(ordered_results) and not keyed_results:
                item_res = ordered_results[valid_idx]
            valid_idx += 1

            if item_res is None:
                err_msg = f"No batch output returned for {pdf_path.name}"
                logger.error(err_msg)
                entry["error"] = err_msg
                continue

            if isinstance(item_res, Exception):
                logger.error(f"Extraction failed for {pdf_path.name}: {item_res}")
                entry["error"] = str(item_res)
                continue

            extracted_data = item_res
            if gdrive_service:
                try:
                    link = get_gdrive_link(gdrive_service, pdf_path.name, folder_id=gdrive_folder_id)
                    if link:
                        extracted_data.gdrive_link = link
                        logger.info(f"Added GDrive link: {link}")
                except Exception as e:
                    logger.warning(f"Failed to fetch GDrive link for {pdf_path.name}: {e}")

            output_path = ingested_dir / f"{pdf_path.stem}.json"
            with open(output_path, "w") as f:
                json.dump(extracted_data.model_dump(), f, indent=2)
            logger.info(f"Extracted data saved to {output_path}")
            entry["json_path"] = output_path

    except typer.Exit:
        for entry in prepared_entries:
            if entry["error"] is None and entry["json_path"] is None:
                entry["error"] = "Batch job failed or timed out"
    except Exception as e:
        logger.error(f"Error during batch LLM extraction: {e}")
        for entry in prepared_entries:
            if entry["error"] is None and entry["json_path"] is None:
                entry["error"] = str(e)
    finally:
        if temp_jsonl_path and os.path.exists(temp_jsonl_path):
            os.remove(temp_jsonl_path)

    return prepared_entries


def reextract_invoice_sync(invoice_path: Path, previous_data: dict, validation_error: str) -> InvoiceData:
    """
    Performs a fast 1-shot synchronous Gemini call to fix an extraction that failed math/VAT validation.
    Preserves the existing gdrive_link from previous_data.
    """
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY not found in environment.")

    client = _create_genai_client(api_key)
    ai_model = os.getenv("AI_MODEL", "gemini-flash-latest")

    pdf_bytes = invoice_path.read_bytes()
    correction_prompt = (
        f"Filename: {invoice_path.name}\n"
        f"Current date: {datetime.now().strftime('%Y-%m-%d')}\n\n"
        "A previous extraction of this invoice failed validation with the following error:\n"
        f"ERROR: {validation_error}\n\n"
        "Previous extracted JSON:\n"
        f"{json.dumps(previous_data, indent=2)}\n\n"
        "Please carefully re-read the attached invoice/receipt image, identify where the previous extraction "
        "misread numbers, missed a VAT rate bucket (0%, 10%, 13%, 20%), or misread the date, and return the corrected "
        "structured JSON where all sums and VAT calculations are mathematically consistent."
    )

    logger.info(f"Running 1-shot synchronous Gemini correction for {invoice_path.name}...")
    response = call_with_retry(
        client.models.generate_content,
        model=ai_model,
        contents=[
            types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"),
            correction_prompt,
        ],
        config=types.GenerateContentConfig(
            system_instruction=EXTRACTION_SYSTEM_INSTRUCTION,
            response_mime_type="application/json",
            response_schema=InvoiceData,
        ),
    )

    if isinstance(getattr(response, "text", None), str) and response.text.strip():
        corrected = InvoiceData.model_validate(json.loads(response.text))
    elif getattr(response, "parsed", None) is not None:
        corrected = InvoiceData.model_validate(response.parsed)
    else:
        raise RuntimeError("Empty response from synchronous Gemini correction call.")

    if previous_data.get("gdrive_link"):
        corrected.gdrive_link = previous_data["gdrive_link"]

    return corrected


def ingest_run(
    invoice_path: str = typer.Argument(..., help="Path to the invoice file (e.g., PDF, PNG).")
):
    """
    Ingests a single invoice via Gemini Batch API and outputs JSON data.
    """
    invoice_file = Path(invoice_path)
    if not invoice_file.exists():
        ingest_dir = os.getenv("INGEST_DIR", "ingest")
        resolved_path = Path.cwd() / ingest_dir / invoice_path
        if resolved_path.exists():
            invoice_file = resolved_path
        else:
            logger.error(f"Invoice file not found: {invoice_path} (also checked {resolved_path})")
            raise typer.Exit(code=1)

    try:
        invoice_file = _prepare_pdf_file(invoice_file)
    except Exception as e:
        logger.error(f"Failed to prepare invoice file: {e}")
        raise typer.Exit(code=1)

    ingested_dir = Path(os.getenv("INGESTED_DIR", "ingested"))
    ingested_dir.mkdir(parents=True, exist_ok=True)

    logger.info(f"Ingesting invoice: {invoice_path}")

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        logger.error("GEMINI_API_KEY not found in environment.")
        raise typer.Exit(code=1)

    try:
        client = _create_genai_client(api_key)
        logger.info(f"Submitting {invoice_file.name} in batch mode using Files API...")

        schema_dict = clean_schema(InvoiceData.model_json_schema())
        request_payload = _build_extraction_request(invoice_file, schema_dict)

        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as temp_jsonl:
            temp_jsonl.write(json.dumps(request_payload) + "\n")
            temp_jsonl_path = temp_jsonl.name

        try:
            uploaded_file = call_with_retry(
                client.files.upload,
                file=temp_jsonl_path,
                config={"mime_type": "application/jsonl"},
            )
            logger.info(f"Uploaded request file: {uploaded_file.name}")

            ai_model = os.getenv("AI_MODEL", "gemini-flash-latest")
            job = call_with_retry(
                client.batches.create,
                model=ai_model,
                src=uploaded_file.name,
            )
            logger.info(f"Batch job created: {job.name}")

            job_status = _poll_batch_job(client, job.name)
            results = download_batch_results(client, job_status)
            if not results:
                logger.error("No data extracted from the batch job.")
                raise typer.Exit(code=3)

            extracted_data = results[0]

            try:
                service = get_gdrive_service()
                if service:
                    link = get_gdrive_link(service, invoice_file.name)
                    if link:
                        extracted_data.gdrive_link = link
                        logger.info(f"Added GDrive link: {link}")
            except Exception as e:
                logger.warning(f"Failed to fetch GDrive link: {e}")

            output_path = ingested_dir / f"{invoice_file.stem}.json"
            with open(output_path, "w") as f:
                json.dump(extracted_data.model_dump(), f, indent=2)

            logger.info(f"Extracted data saved to {output_path}")
            typer.echo(str(output_path.absolute()))

        finally:
            if os.path.exists(temp_jsonl_path):
                os.remove(temp_jsonl_path)

    except typer.Exit:
        raise
    except Exception as e:
        logger.error(f"Error during LLM extraction: {e}")
        raise typer.Exit(code=1)
