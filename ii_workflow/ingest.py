import os
import re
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

DEFAULT_AI_MODEL = "gemini-helium"

KNOWN_SUPERSEDED_MODELS = {
    "gemini-2.0-flash",
    "gemini-2.0-flash-001",
    "gemini-2.0-flash-lite",
    "gemini-2.0-flash-lite-001",
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-3-flash-preview",
    "gemini-3.5-flash",
    "gemini-3.6-flash",
    "gemini-3.7-flash",
    "gemini-3.8-flash",
    "gemini-4-argon",
    "gemini-4-hydrogen",
}

KNOWN_BASELINE_GEN4_MODELS = {
    "gemini-helium",
    "gemini-4-helium",
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-4-carbon",
    "gemini-4-argon",
}

LEGACY_UNVERSIONED_MODELS = {"gemini-pro", "gemini-flash", "gemini-ultra"}

SPECIALIZED_MODEL_TOKENS = (
    "tts", "live", "image", "transcribe", "embedding", "robotics", "translate",
    "omni", "decision", "cyber", "banana", "lyria", "genie", "veo", "imagen",
    "gemma", "preview", "exp", "latest", "customtools", "computer-use",
    "deep-research", "antigravity", "audio", "vision", "aqa",
)

DEPRECATION_KEYWORDS = (
    "deprecat", "shut down", "shutdown", "retir", "discontinu",
    "replaced by", "migrate to", "no longer available",
)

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
    "Extract every VAT rate printed on the invoice into vat_breakdown (at least 1 entry, e.g., 0%, 4.9%, 10%, 13%, 20%, 7%, 19%, or any other printed rate), "
    "with each entry containing vat_rate (percentage number, e.g. 4.9 for 4.9%), net_amount, and tax_amount. "
    "Verify arithmetic consistency before answering: "
    "the sum of net_amount across vat_breakdown must equal total_invoice_amount_net; "
    "the sum of tax_amount across vat_breakdown must equal total_invoice_amount_tax; "
    "total_invoice_amount_net + total_invoice_amount_tax must equal total_invoice_amount_gross; "
    "and for every entry, tax_amount must match net_amount * (vat_rate / 100) within 0.02. "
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


def _create_genai_client(api_key: str, timeout_seconds: int | None = None) -> Client:
    """Creates a Google GenAI Client with configured HTTP timeout."""
    timeout_sec = timeout_seconds if timeout_seconds is not None else int(os.getenv("GEMINI_HTTP_TIMEOUT_SECONDS", "120"))
    http_options = types.HttpOptions(timeout=timeout_sec * 1000)
    return Client(api_key=api_key, http_options=http_options)


def _build_retry_thinking_config(model_name: str) -> types.ThinkingConfig:
    """
    Builds a bounded ThinkingConfig for fast 1-shot synchronous correction retries.
    Gemini 3+, Gemini 4 (including gemini-helium), and *-latest models require thinking_level
    (thinking_budget returns HTTP 400 on Gemini 4/Helium). Only legacy Gemini 2.5 uses thinking_budget.
    """
    level_env = os.getenv("GEMINI_RETRY_THINKING_LEVEL")
    if level_env:
        level_enum = getattr(types.ThinkingLevel, level_env.strip().upper(), types.ThinkingLevel.LOW)
        return types.ThinkingConfig(thinking_level=level_enum)

    budget_env = os.getenv("GEMINI_RETRY_THINKING_BUDGET")
    if budget_env:
        return types.ThinkingConfig(thinking_budget=int(budget_env))

    if "gemini-2.5" in model_name.lower():
        return types.ThinkingConfig(thinking_budget=1024)
    return types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW)


def _is_newer_successor_model(candidate_id: str) -> bool:
    """
    Returns True if candidate_id is a general-purpose GA Gemini model representing a newer
    generation (e.g. gemini-5-*, gemini-4.5-*) or a new GA element-named model beyond the
    current Gemini 4 baseline (helium/hydrogen/neon/carbon/argon).
    """
    if not candidate_id.startswith("gemini-"):
        return False
    if any(token in candidate_id for token in SPECIALIZED_MODEL_TOKENS):
        return False
    if candidate_id in KNOWN_BASELINE_GEN4_MODELS or candidate_id in LEGACY_UNVERSIONED_MODELS:
        return False

    # Versioned Gemini models (e.g. gemini-5-flash, gemini-4.5-flash, gemini-3.8-flash)
    ver_match = re.match(r"^gemini-(\d+)(?:\.(\d+))?(?:-|$)", candidate_id)
    if ver_match:
        major = int(ver_match.group(1))
        minor = int(ver_match.group(2) or 0)
        return major > 4 or (major == 4 and minor > 0)

    # Non-numeric element-named GA Gemini models (e.g. gemini-lithium)
    return True


def check_ai_model_status(client: Client, model_name: str) -> None:
    """
    Non-blocking startup check that inspects the configured Gemini model's metadata and live
    model catalog, logging warnings if the model is deprecated, retiring, missing, or if
    newer general-purpose successor models are available.
    """
    model_id = model_name.removeprefix("models/").strip().lower()
    if not model_id:
        return

    warnings_emitted = False

    # 1. Inspect configured model metadata via models.get
    try:
        info = client.models.get(model=model_id)
        if info is not None:
            desc = info.description if isinstance(getattr(info, "description", None), str) else ""
            display = info.display_name if isinstance(getattr(info, "display_name", None), str) else ""
            labels = info.labels if isinstance(getattr(info, "labels", None), dict) else {}
            extra = info.model_extra if isinstance(getattr(info, "model_extra", None), dict) else {}

            meta_pieces = [desc, display]
            meta_pieces.extend(f"{k}={v}" for k, v in labels.items() if isinstance(v, str))
            for k, v in extra.items():
                if v and any(tok in str(k).lower() for tok in ("deprecat", "shutdown", "retir", "stage", "lifecycle", "replace")):
                    meta_pieces.append(f"{k}={v}")

            combined_meta = " | ".join(p for p in meta_pieces if p)
            combined_lower = combined_meta.lower()
            has_deprecation_field = any(
                extra.get(k) for k in ("deprecationTime", "deprecation_time", "shutdownDate", "shutdown_date", "replacementModel", "replacement_model")
            )

            if has_deprecation_field or any(kw in combined_lower for kw in DEPRECATION_KEYWORDS):
                logger.warning(
                    f"Configured AI_MODEL '{model_id}' appears deprecated or retiring ({combined_meta}). "
                    "Consider upgrading to a newer Gemini model: https://aistudio.google.com/docs/choosing-a-model"
                )
                warnings_emitted = True
    except Exception as e:
        err_str = str(e)
        if "404" in err_str or "NOT_FOUND" in err_str.upper():
            logger.warning(
                f"Configured AI_MODEL '{model_id}' was not found via Gemini API (it may have been shut down). "
                "Check https://aistudio.google.com/docs/models for current models."
            )
            warnings_emitted = True
        else:
            logger.debug(f"Skipping models.get deprecation check for '{model_id}' due to API error: {e}")

    # 2. Check known superseded models
    if model_id in KNOWN_SUPERSEDED_MODELS or model_id.startswith(("gemini-1.", "gemini-2.0")):
        logger.warning(
            f"Configured AI_MODEL '{model_id}' is superseded/deprecated. "
            f"Recommended upgrade: '{DEFAULT_AI_MODEL}' (see https://aistudio.google.com/docs/choosing-a-model)."
        )
        warnings_emitted = True

    # 3. Scan live Gemini model catalog via models.list
    try:
        listed = client.models.list()
        catalog_ids: set[str] = set()
        successor_candidates: set[str] = set()

        for m in listed or []:
            raw_name = getattr(m, "name", None)
            if not isinstance(raw_name, str) or not raw_name:
                continue
            cid = raw_name.removeprefix("models/").strip().lower()
            if not cid.startswith("gemini-"):
                continue

            actions = getattr(m, "supported_actions", None)
            if isinstance(actions, (list, tuple, set)) and actions:
                if "generateContent" not in actions and "generate_content" not in actions:
                    continue

            catalog_ids.add(cid)
            if _is_newer_successor_model(cid):
                successor_candidates.add(cid)

        if catalog_ids:
            if not model_id.endswith("-latest") and model_id not in catalog_ids:
                logger.warning(
                    f"Configured AI_MODEL '{model_id}' is not listed in the active Gemini API catalog. "
                    "Check https://aistudio.google.com/docs/choosing-a-model for current recommended models."
                )
                warnings_emitted = True

            if successor_candidates and model_id not in successor_candidates:
                sorted_candidates = ", ".join(sorted(successor_candidates))
                logger.warning(
                    f"Newer Gemini model(s) detected in API catalog: {sorted_candidates}. "
                    f"Current AI_MODEL is '{model_id}' — review https://aistudio.google.com/docs/choosing-a-model for upgrade recommendations."
                )
                warnings_emitted = True
    except Exception as e:
        logger.debug(f"Skipping models.list catalog check for '{model_id}' due to API error: {e}")

    if not warnings_emitted:
        logger.info(f"AI model check passed: '{model_id}' is active and up-to-date.")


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


def clean_schema(schema: dict, defs: dict | None = None) -> dict:
    """
    Cleans a Pydantic JSON schema to be compatible with Gemini REST API Schema,
    recursively inlining $ref pointers from $defs.
    """
    if defs is None:
        defs = schema.get("$defs", {})

    if "$ref" in schema:
        ref_path = schema["$ref"]
        ref_name = ref_path.rsplit("/", 1)[-1]
        if ref_name in defs:
            resolved = clean_schema(defs[ref_name], defs=defs)
            if "description" in schema and "description" not in resolved:
                resolved["description"] = schema["description"]
            return resolved

    cleaned = {}
    for k, v in schema.items():
        if k in ("title", "default", "anyOf", "$defs", "$ref"):
            continue
        if isinstance(v, dict):
            cleaned[k] = clean_schema(v, defs=defs)
        elif isinstance(v, list):
            cleaned[k] = [clean_schema(item, defs=defs) if isinstance(item, dict) else item for item in v]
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

    generation_config: dict = {
        "responseMimeType": "application/json",
        "responseSchema": schema_dict,
    }
    thinking_level_env = os.getenv("AI_THINKING_LEVEL")
    if thinking_level_env:
        generation_config["thinkingConfig"] = {"thinkingLevel": thinking_level_env.strip().upper()}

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
            "generationConfig": generation_config,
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
        ai_model = os.getenv("AI_MODEL", DEFAULT_AI_MODEL)
        check_ai_model_status(client, ai_model)
        logger.info(f"Submitting batch of {len(valid_pdfs)} invoice(s) in a single Gemini Batch Job (model={ai_model})...")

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
    Performs a fast, bounded 1-shot synchronous Gemini call to fix an extraction that failed
    math/VAT validation. Preserves the existing gdrive_link from previous_data.
    """
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY not found in environment.")

    retry_timeout = int(os.getenv("GEMINI_RETRY_TIMEOUT_SECONDS", "60"))
    client = _create_genai_client(api_key, timeout_seconds=retry_timeout)
    retry_model = os.getenv("AI_RETRY_MODEL") or os.getenv("AI_MODEL", DEFAULT_AI_MODEL)
    thinking_config = _build_retry_thinking_config(retry_model)

    pdf_bytes = invoice_path.read_bytes()
    correction_prompt = (
        f"Filename: {invoice_path.name}\n"
        f"Current date: {datetime.now().strftime('%Y-%m-%d')}\n\n"
        "A previous extraction of this invoice failed validation with the following error:\n"
        f"ERROR: {validation_error}\n\n"
        "Previous extracted JSON:\n"
        f"{json.dumps(previous_data, indent=2)}\n\n"
        "Please carefully re-read the attached invoice/receipt image, identify where the previous extraction "
        "misread numbers, missed a VAT rate bucket in vat_breakdown (such as 4.9%, 10%, 13%, 20%, 0%, etc.), "
        "or misread the date, and return the corrected structured JSON. "
        "Report every VAT rate actually printed on the receipt as its own vat_breakdown entry; "
        "never force-fit amounts into an incorrect VAT rate bucket if the receipt is genuinely illegible."
    )

    logger.info(f"Running bounded 1-shot synchronous Gemini correction for {invoice_path.name} (model={retry_model}, timeout={retry_timeout}s)...")
    response = call_with_retry(
        client.models.generate_content,
        max_retries=1,
        model=retry_model,
        contents=[
            types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"),
            correction_prompt,
        ],
        config=types.GenerateContentConfig(
            system_instruction=EXTRACTION_SYSTEM_INSTRUCTION,
            response_mime_type="application/json",
            response_schema=InvoiceData,
            thinking_config=thinking_config,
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
        ai_model = os.getenv("AI_MODEL", DEFAULT_AI_MODEL)
        check_ai_model_status(client, ai_model)
        logger.info(f"Submitting {invoice_file.name} in batch mode using Files API (model={ai_model})...")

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
