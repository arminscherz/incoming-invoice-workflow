import os
import shutil
import json
from pathlib import Path
import typer
from loguru import logger

from ii_workflow.ingest import ingest_batch, reextract_invoice_sync
from ii_workflow.validate import validate_run, get_last_validation_error
from ii_workflow.record import record_run, google_sheets_batch_cache


def get_dir(env_var_name: str, default_name: str, work_dir: Path) -> Path:
    """Helper to get and create a directory from environment variables."""
    dir_path = Path(os.getenv(env_var_name, default_name))
    if not dir_path.is_absolute():
        dir_path = work_dir / dir_path
    dir_path.mkdir(parents=True, exist_ok=True)
    return dir_path


def process_run(
    bank_statement: str = typer.Option(None, "--bank_statement", help="Path to the bank account data file (.xlsx)."),
    result_csv: str = typer.Option("invoices_record.csv", "--result_csv", help="Filename or path for the output CSV."),
):
    """
    Orchestrator: Combines batch ingest, validate (with 1-shot retry), and record steps for a batch of invoices.
    """
    logger.info("Starting process orchestrator for batch of invoices...")

    work_dir = Path(os.getenv("WORK_DIR", "."))

    # 1. Ensure all directories exist
    ingest_dir = get_dir("INGEST_DIR", "ingest", work_dir)
    ingested_dir = get_dir("INGESTED_DIR", "ingested", work_dir)
    validated_dir = get_dir("VALIDATED_DIR", "validated", work_dir)
    json_archive_dir = get_dir("JSON_ARCHIVE_DIR", "json_archive", work_dir)
    scan_archive_dir = get_dir("SCAN_ARCHIVE_DIR", "scan_archive", work_dir)
    error_dir = get_dir("ERROR_DIR", "error", work_dir)

    # 2. Find bank statement if not provided via argument
    resolved_bank_stmt = bank_statement
    if not resolved_bank_stmt:
        xlsx_files = [f for f in ingest_dir.glob("*.xlsx") if not f.name.startswith("~$")]
        if xlsx_files:
            xlsx_files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
            if len(xlsx_files) > 1:
                logger.warning(f"Multiple bank statements found in {ingest_dir}. Using the youngest one: {xlsx_files[0].name}")
            else:
                logger.info(f"Auto-detected bank statement: {xlsx_files[0].name}")
            resolved_bank_stmt = str(xlsx_files[0])

    # 3. Discover supported files
    supported_extensions = {".pdf", ".png", ".jpg", ".jpeg"}
    invoice_files = sorted(
        [f for f in ingest_dir.iterdir() if f.is_file() and f.suffix.lower() in supported_extensions],
        key=lambda f: f.name,
    )

    if not invoice_files:
        logger.info(f"No invoice files found in {ingest_dir}")
        return

    # Step 1: Combined Batch Ingest for all discovered invoices
    logger.info(f"Step 1: Batch Ingest ({len(invoice_files)} invoice(s))")
    batch_results = ingest_batch(invoice_files, ingested_dir)

    execution_results = []

    # Cache Google Sheets duplicate lookup once for the entire batch
    with google_sheets_batch_cache():
        for item in batch_results:
            scan_file: Path = item["scan_file"]
            intermediate_json: Path | None = item.get("json_path")
            ingest_error: str | None = item.get("error")

            logger.info(f"--- Processing {scan_file.name} ---")
            validated_json = validated_dir / f"{scan_file.stem}-validated.json"

            success = False
            error_details = "Unknown error"

            try:
                if ingest_error or not intermediate_json or not intermediate_json.exists():
                    logger.error(f"Ingest failed for {scan_file.name}: {ingest_error or 'Missing output JSON'}")
                    error_details = "Step: Ingest"
                    raise typer.Exit(code=1)

                # Step 2: Validate (with 1-shot synchronous correction retry on validation error exit code 3)
                logger.info("Step 2: Validate")
                try:
                    validate_run(str(intermediate_json), bank_statement=resolved_bank_stmt)
                except typer.Exit as e:
                    if e.exit_code == 3:
                        val_err = get_last_validation_error() or "Validation failed"
                        logger.warning(
                            f"Validation failed for {scan_file.name} ({val_err}). "
                            "Attempting 1-shot synchronous Gemini correction..."
                        )
                        try:
                            with open(intermediate_json, "r") as f:
                                prev_data = json.load(f)
                            corrected = reextract_invoice_sync(scan_file, prev_data, val_err)
                            with open(intermediate_json, "w") as f:
                                json.dump(corrected.model_dump(), f, indent=2)
                            logger.info(f"Re-running Validate after 1-shot correction for {scan_file.name}...")
                            validate_run(str(intermediate_json), bank_statement=resolved_bank_stmt)
                        except typer.Exit as retry_exit:
                            if retry_exit.exit_code != 0:
                                error_details = "Step: Validate"
                                raise
                        except Exception as retry_err:
                            logger.error(f"1-shot correction failed for {scan_file.name}: {retry_err}")
                            error_details = "Step: Validate"
                            raise typer.Exit(code=3)
                    elif e.exit_code != 0:
                        error_details = "Step: Validate"
                        raise

                if not validated_json.exists():
                    logger.error(f"Validate failed to produce {validated_json}")
                    error_details = "Step: Validate (Missing output)"
                    raise typer.Exit(code=1)

                # Step 3: Record
                logger.info("Step 3: Record")
                try:
                    record_run(
                        str(validated_json),
                        result_csv=result_csv,
                        scan_file=str(scan_file),
                        scan_archive_dir=str(scan_archive_dir),
                    )
                except typer.Exit as e:
                    if e.exit_code != 0:
                        error_details = "Step: Record"
                        raise
                    else:
                        logger.info("Record finished successfully (possibly as duplicate).")

                success = True

            except typer.Exit as e:
                if e.exit_code != 0:
                    logger.error(f"Processing failed for {scan_file.name} at some step.")
                else:
                    success = True
            except Exception as e:
                logger.exception(f"Unexpected error processing {scan_file.name}: {e}")
                error_details = f"Unexpected: {str(e)}"

            # 4. Archiving and Cleanup
            try:
                if success:
                    status = "SUCCESS"
                    reason = ""

                    try:
                        if validated_json.exists():
                            with open(validated_json, "r") as f:
                                data = json.load(f)
                                if not data.get("gdrive_link"):
                                    status = "WARNING"
                                    reason = "Missing GDrive link"
                                elif resolved_bank_stmt and data.get("payment_method") == "bar":
                                    status = "WARNING"
                                    reason = "Bank lookup failed"
                    except Exception as e:
                        logger.warning(f"Could not read validated JSON for summary: {e}")

                    execution_results.append({"invoice": scan_file.name, "status": status, "reason": reason})

                    logger.info(f"Archiving successful file {scan_file.name}")
                    if scan_file.exists():
                        shutil.move(str(scan_file), str(scan_archive_dir / scan_file.name))

                    if intermediate_json and intermediate_json.exists():
                        shutil.move(str(intermediate_json), str(json_archive_dir / intermediate_json.name))

                    if validated_json.exists():
                        shutil.move(str(validated_json), str(json_archive_dir / validated_json.name))
                else:
                    execution_results.append({"invoice": scan_file.name, "status": "ERROR", "reason": error_details})
                    logger.warning(f"Moving failed file {scan_file.name} to ERROR_DIR")
                    if scan_file.exists():
                        shutil.move(str(scan_file), str(error_dir / scan_file.name))
            except Exception as e:
                logger.error(f"Failed to move files during cleanup for {scan_file.name}: {e}")

    logger.info("Batch processing completed.")

    # 5. Output Summary
    logger.info("=== Process Summary ===")
    success_count = 0
    warning_count = 0
    error_count = 0

    for res in execution_results:
        status = res["status"]
        reason_str = f" - {res['reason']}" if res["reason"] else ""
        logger.info(f"[{status}] {res['invoice']}{reason_str}")

        if status == "SUCCESS":
            success_count += 1
        elif status == "WARNING":
            warning_count += 1
        elif status == "ERROR":
            error_count += 1

    logger.info(
        f"Summary: Total: {len(execution_results)} | Success: {success_count} | "
        f"Warning: {warning_count} | Error: {error_count}"
    )
