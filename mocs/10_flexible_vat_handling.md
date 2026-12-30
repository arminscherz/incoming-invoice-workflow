# MOC: Flexible VAT Breakdown

## Goal

Replace the fixed flat VAT fields (`0%`, `10%`, `13%`, `20%`) in `InvoiceData` with a generic, rate-agnostic `vat_breakdown` list (cardinality `1..n`) so any VAT rate (including Austria's `4.9%`, `10%`, `13%`, `20%`, `0%`, or foreign rates like Germany's `7%`/`19%`) is extracted, validated, exported to CSV, and embedded into ZUGFeRD/Factur-X XML without future schema changes.

## Functional Requirements

### 1. Flexible VAT Schema (`ii_workflow/models.py`)
- Add a nested Pydantic model `VatBreakdownItem`:
  - `vat_rate: float` — VAT percentage rate (e.g., `0.0`, `4.9`, `10.0`, `13.0`, `20.0`, `19.0`; must be `>= 0`).
  - `net_amount: float` — Net taxable amount for this VAT rate.
  - `tax_amount: float` — Tax amount for this VAT rate.
- Replace the 8 flat fields (`tax_amount_{0,10,13,20}_percent_VAT` and `net_amount_{0,10,13,20}_percent_VAT`) on `InvoiceData` with:
  - `vat_breakdown: list[VatBreakdownItem]` (`min_length=1` in schema / validated as cardinality `1..n`, with each entry representing one VAT rate present on the invoice).
  - Example for `Stroeck_20261223.pdf`:
    ```json
    "vat_breakdown": [
      {"vat_rate": 10.0, "net_amount": 3.18, "tax_amount": 0.32},
      {"vat_rate": 4.9, "net_amount": 9.72, "tax_amount": 0.48}
    ]
    ```
- **Legacy JSON backward-compatibility loader**: Add a Pydantic `@model_validator(mode="before")` on `InvoiceData` that does not alter the generated JSON schema, but transparently converts legacy JSONs containing flat `net_amount_*_percent_VAT` / `tax_amount_*_percent_VAT` fields (when `vat_breakdown` is absent) into `vat_breakdown` entries so archived JSONs and legacy fixtures continue to load cleanly.

### 2. Schema Resolution & Extraction Prompt (`ii_workflow/ingest.py`)
- **`clean_schema()` `$ref` / `$defs` resolution**: Inline all `$ref` pointers from `$defs` recursively so the nested `list[VatBreakdownItem]` schema is valid for Gemini's Batch REST API `responseSchema` (with `minItems: 1`).
- **Updated Extraction Prompt**: Instruct Gemini to extract every VAT rate shown on the invoice into `vat_breakdown` (at least 1 entry; e.g., `0%`, `4.9%`, `10%`, `13%`, `20%`, or any other printed rate) and verify that `sum(net_amount) == total_invoice_amount_net`, `sum(tax_amount) == total_invoice_amount_tax`, `net + tax == gross`, and `tax_amount ≈ net_amount * (vat_rate / 100)`.

### 3. Generic VAT Validation & Tip Allocation (`ii_workflow/validate.py`)
- Require `len(invoice.vat_breakdown) >= 1` (exit code `3` if empty) and `item.vat_rate >= 0` (exit code `3` if negative).
- Soft warning for 0% VAT: warn if any entry with `vat_rate == 0` has `tax_amount > 0` (kept as extracted; downstream VAT consistency check fails with exit code `3`).
- Compute `sum_taxes = sum(item.tax_amount for item in invoice.vat_breakdown)` and `sum_net_amounts = sum(item.net_amount for item in invoice.vat_breakdown)`.
- Validate:
  - Gross == Net + Tax (±0.05)
  - `sum_taxes == total_invoice_amount_tax` (±0.05)
  - `sum_net_amounts == total_invoice_amount_net` (±0.05)
  - For every entry in `vat_breakdown`: `abs(item.tax_amount - item.net_amount * (item.vat_rate / 100.0)) <= 0.02` (exit code `3` on failure).
- **Tip allocation to 0% VAT**:
  - When `tip_amount > 0`, locate any `0%` entry in `vat_breakdown`:
    - If none exists (or its `net_amount == 0`), add/update a `VatBreakdownItem(vat_rate=0.0, net_amount=invoice.tip_amount, tax_amount=0.0)`.
    - If a `0%` entry already matches `tip_amount` (±0.05), skip silently.
    - If a `0%` entry has a different non-zero `net_amount`, log a warning and leave unchanged.

### 4. Dynamic CSV Projection & Generic ZUGFeRD Tax Breakdown (`ii_workflow/record.py`)
- **CSV Export Projection**: When preparing the row dictionary for `csv.DictWriter`, dynamically query `invoice.vat_breakdown` to populate:
  - `net_amount_0_percent_VAT`: sum of `net_amount` where `vat_rate == 0`
  - `net_amount_10_percent_VAT`: sum of `net_amount` where `vat_rate == 10`
  - `net_amount_20_percent_VAT`: sum of `net_amount` where `vat_rate == 20`
  - `net_amount_other_percent_VAT`: sum of `net_amount` for **all** entries whose `vat_rate` is NOT `0`, `10`, or `20` (e.g., `4.9%`, `13%`, `7%`, `19%`)
  - Also compute `tax_amount_0_percent_VAT`, `tax_amount_10_percent_VAT`, `tax_amount_20_percent_VAT`, `tax_amount_other_percent_VAT` (and `net_amount_13_percent_VAT` / `tax_amount_13_percent_VAT` if referenced in `RESULT_COLUMNS`), all formatted as German decimal strings (`"9,72"`).
- **ZUGFeRD/Factur-X BASIC WL XML**:
  - Build `<ram:ApplicableTradeTax>` entries directly from `invoice.vat_breakdown` (coalescing duplicate rates, skipping all-zero entries when other entries exist):
    - `CategoryCode`: `"Z"` when `vat_rate == 0`, `"S"` when `vat_rate > 0`.
    - `RateApplicablePercent`: clean numeric representation (e.g., `4.9`, `10`, `20`, `0`).
  - Preserve Option A tip-consistent monetary summation (`LineTotalAmount`, `TaxBasisTotalAmount`, `TaxTotalAmount`, `GrandTotalAmount`, `DuePayableAmount`).

## Implementation Details

- `ii_workflow/models.py`: Add `VatBreakdownItem`, update `InvoiceData` with `vat_breakdown: list[VatBreakdownItem]` and legacy flat-field migration validator.
- `ii_workflow/ingest.py`: Update `clean_schema()` to inline `$ref`/`$defs` and update extraction prompt for `vat_breakdown`.
- `ii_workflow/validate.py`: Validate arbitrary `vat_breakdown` entries and allocate tips into a `0%` `VatBreakdownItem`.
- `ii_workflow/record.py`: Add helper `compute_vat_csv_fields(invoice)` for CSV export (`0%`, `10%`, `20%`, `other`) and generate `<ram:ApplicableTradeTax>` dynamically from `invoice.vat_breakdown`.

## Testing Strategy

Add dedicated tests in `tests/test_flexible_vat.py` (and keep all existing tests passing with zero leftover files):
1. `test_schema_clean_resolves_vat_breakdown_ref`: `clean_schema(InvoiceData.model_json_schema())` has no `$defs` or `$ref`, contains `vat_breakdown` array with `minItems: 1` and item properties `vat_rate`, `net_amount`, `tax_amount`.
2. `test_validate_stroeck_4_9_and_10_percent_vat_passes`: Ströck receipt (`10%`: `3.18 / 0.32`, `4.9%`: `9.72 / 0.48`, gross `13.70`) passes all math and VAT consistency checks.
3. `test_validate_arbitrary_vat_rate_inconsistency_fails_code_3`: Inconsistent `4.9%` (or `19%`) tax fails with exit code `3`.
4. `test_validate_empty_vat_breakdown_fails_code_3`: Empty `vat_breakdown` fails with exit code `3`.
5. `test_validate_tip_allocation_adds_zero_percent_vat_bucket`: Invoice with `tip_amount > 0` appends a `0.0%` `VatBreakdownItem` to `vat_breakdown`.
6. `test_record_csv_projects_0_10_20_and_other_vat_columns`: Verifies `net_amount_0_percent_VAT`, `net_amount_10_percent_VAT`, `net_amount_20_percent_VAT`, and `net_amount_other_percent_VAT` (summing `4.9%` + `13%` into `other`).
7. `test_zugferd_generates_valid_xml_for_4_9_and_10_percent_vat`: Verifies Ströck hybrid PDF/A-3 XML includes both `10` and `4.9` `ApplicableTradeTax` blocks and passes official Factur-X BASIC WL XSD & Schematron.
