from typing import Any, Optional
from pydantic import BaseModel, Field, model_validator


class VatBreakdownItem(BaseModel):
    vat_rate: float = Field(..., description="VAT percentage rate (e.g., 0.0, 4.9, 10.0, 13.0, 20.0, 19.0).")
    net_amount: float = Field(..., description="Net taxable amount for this VAT rate.")
    tax_amount: float = Field(..., description="Tax amount for this VAT rate.")


class InvoiceData(BaseModel):
    vendor_name: str = Field(..., description="Name of the vendor/company issuing the invoice.")
    purchase_category: str = Field(..., description="Category of the purchased products or services in German (e.g. 'Büromaterial', 'Geschäftsessen', 'Telekommunikation', 'Fahrtkosten', ...)")
    invoice_number: str = Field(..., description="The unique identifier/number of the invoice.")
    date: str = Field(..., description="The date of the invoice in ISO 8601 format (YYYY-MM-DD).")
    total_invoice_amount_gross: float = Field(..., description="The total gross amount of the invoice.")
    total_invoice_amount_net: float = Field(..., description="The total net amount of the invoice.")
    total_invoice_amount_tax: float = Field(..., description="The total tax amount of the invoice.")
    tip_amount: float = Field(0.0, description="The tip amount, if specified on the invoice or receipt.")
    total_payment_amount_gross: Optional[float] = Field(None, description="The total payment amount, if a payment receipt is present. May include tips.")
    vat_breakdown: list[VatBreakdownItem] = Field(
        ...,
        min_length=1,
        description="List of VAT buckets present on the invoice (cardinality 1 to n). Include one entry per VAT rate printed on the invoice (e.g., 0%, 4.9%, 10%, 13%, 20%, or any other rate).",
    )
    currency: str = Field("EUR", description="3-letter currency code (e.g., EUR, USD).")
    iban: Optional[str] = Field(None, description="The IBAN of the vendor for payment.")
    payment_method: Optional[str] = Field(None, description="The payment method used for the transaction (e.g. 'Bankkonto', 'bar', ...).")
    gdrive_link: Optional[str] = Field(None, description="A Google Drive link to the original scan document.")
    vendor_vat_id: Optional[str] = Field(None, description="The VAT ID / UID number of the vendor (e.g., ATU12345678, DE123456789).")
    customer_vat_id: Optional[str] = Field(None, description="The VAT ID / UID number of the customer/buyer (e.g., ATU12345678).")
    customer_name: Optional[str] = Field(None, description="The name of the customer/buyer listed on the invoice.")
    vendor_address_street: Optional[str] = Field(None, description="The street address of the vendor.")
    vendor_address_zip: Optional[str] = Field(None, description="The postal/zip code of the vendor.")
    vendor_address_city: Optional[str] = Field(None, description="The city of the vendor.")
    vendor_address_country: Optional[str] = Field("AT", description="The 2-letter ISO country code of the vendor (e.g. AT, DE, FR). Default is AT.")
    payment_reference: Optional[str] = Field(None, description="The structured payment reference (Zahlungsreferenz / Verwendungszweck / RF Reference) if found on the invoice.")

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_flat_vat_fields(cls, data: Any) -> Any:
        """
        Backward-compatibility loader: converts legacy JSON payloads that still use flat
        net_amount_X_percent_VAT / tax_amount_X_percent_VAT fields into vat_breakdown.
        Does not affect the generated JSON schema sent to Gemini.
        """
        if not isinstance(data, dict) or "vat_breakdown" in data:
            return data

        legacy_specs = [
            (0.0, "net_amount_0_percent_VAT", "tax_amount_0_percent_VAT"),
            (10.0, "net_amount_10_percent_VAT", "tax_amount_10_percent_VAT"),
            (13.0, "net_amount_13_percent_VAT", "tax_amount_13_percent_VAT"),
            (20.0, "net_amount_20_percent_VAT", "tax_amount_20_percent_VAT"),
        ]

        has_any_legacy_key = any(
            nk in data or tk in data for _, nk, tk in legacy_specs
        )

        items: list[dict[str, float]] = []
        for rate, net_key, tax_key in legacy_specs:
            net_val = float(data.get(net_key) or 0.0)
            tax_val = float(data.get(tax_key) or 0.0)
            if net_val != 0.0 or tax_val != 0.0:
                items.append({
                    "vat_rate": rate,
                    "net_amount": net_val,
                    "tax_amount": tax_val,
                })

        if not items:
            if has_any_legacy_key:
                items.append({"vat_rate": 0.0, "net_amount": 0.0, "tax_amount": 0.0})
            else:
                total_net = float(data.get("total_invoice_amount_net") or 0.0)
                total_tax = float(data.get("total_invoice_amount_tax") or 0.0)
                inferred_rate = round((total_tax / total_net) * 100.0, 1) if total_net > 0 and total_tax > 0 else 0.0
                items.append({"vat_rate": inferred_rate, "net_amount": total_net, "tax_amount": total_tax})

        migrated = dict(data)
        migrated["vat_breakdown"] = items
        return migrated
