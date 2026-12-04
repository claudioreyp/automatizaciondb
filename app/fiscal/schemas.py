"""Local POS fiscal contracts. These are not APISUNAT documentBody schemas."""
from decimal import Decimal
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator


FISCAL_DOMICILE_CODE = "0000"
EstablishmentCode = Annotated[str, StringConstraints(strict=True, strip_whitespace=False,
                                                     min_length=4, max_length=4, pattern=r"^[0-9]{4}$")]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class TaxProfile(StrictModel):
    affectation: Literal["10", "20", "30"]
    tax_rate: Decimal = Field(ge=0, le=100, max_digits=5, decimal_places=2)


class SeriesInput(StrictModel):
    document_type: Literal["01", "03", "07", "08"]
    series: str = Field(pattern=r"^[FB][A-Z0-9]{3}$")
    enabled: bool = True

    @model_validator(mode="after")
    def prefix_matches(self):
        if self.document_type == "01" and not self.series.startswith("F"):
            raise ValueError("La serie de factura debe comenzar con F")
        if self.document_type == "03" and not self.series.startswith("B"):
            raise ValueError("La serie de boleta debe comenzar con B")
        return self


class SettingsInput(StrictModel):
    expected_version: int = Field(ge=0)
    environment: Literal["mock", "development", "production"] = "mock"
    ruc: str = Field(pattern=r"^\d{11}$")
    legal_name: str = Field(min_length=1, max_length=180)
    address: str = Field(default="", max_length=300)
    establishment_code: EstablishmentCode = FISCAL_DOMICILE_CODE
    ubigeo: str = Field(default="", pattern=r"^(?:[0-9]{6})?$")
    currency: Literal["PEN"] = "PEN"
    tax_regime: Literal["NRUS", "RER", "RMT", "GENERAL"]
    verification_confirmed: bool
    verification_note: str = Field(default="", max_length=2000)
    default_affectation: Literal["10", "20", "30"] = "10"
    default_tax_rate: Decimal = Field(default=Decimal("18"), ge=0, le=100, decimal_places=2)
    reduced_rate_verified: bool = False
    tax_profiles: dict[str, TaxProfile] = Field(default_factory=dict, max_length=1000)
    series: list[SeriesInput] = Field(max_length=12)

    @field_validator("tax_profiles")
    @classmethod
    def profile_keys(cls, profiles):
        if any(key != "delivery" and not re.fullmatch(r"[1-9]\d*", key) for key in profiles):
            raise ValueError("Los perfiles se identifican por product_id o delivery")
        return profiles

    @model_validator(mode="after")
    def unique_series(self):
        keys = [(item.document_type, item.series) for item in self.series]
        if len(keys) != len(set(keys)):
            raise ValueError("Las series no pueden repetirse")
        return self


class CustomerInput(StrictModel):
    document_type: Literal["DNI", "RUC"] | None = None
    document_number: str | None = Field(default=None, max_length=11)
    name: str | None = Field(default=None, max_length=180)
    email: str | None = Field(default=None, max_length=254)

    @model_validator(mode="after")
    def valid_format(self):
        self.document_number = self.document_number or None
        self.name = self.name or None
        self.email = self.email or None
        if self.document_number:
            expected = 8 if self.document_type == "DNI" else 11 if self.document_type == "RUC" else 0
            if not re.fullmatch(r"\d{%d}" % expected, self.document_number):
                raise ValueError("El documento debe tener 8 dígitos para DNI o 11 para RUC")
        elif self.document_type:
            raise ValueError("Completa el número de documento seleccionado")
        if self.email and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", self.email):
            raise ValueError("El correo no tiene un formato válido")
        return self


class PreviewInput(StrictModel):
    order_id: int = Field(gt=0)
    expected_version: int = Field(ge=1)
    document_type: Literal["01", "03", "07", "08"]
    customer: CustomerInput = Field(default_factory=CustomerInput)
    buyer_identification_requested: bool = False
    original_document_id: str | None = Field(default=None, max_length=36)
    reason: str | None = Field(default=None, max_length=500)
    reason_code: str | None = Field(default=None, pattern=r"^[0-9]{2}$")
    adjustment_amount: Decimal | None = Field(default=None, gt=0, lt=Decimal("100000000"), decimal_places=2)

    @model_validator(mode="after")
    def note_fields(self):
        if self.buyer_identification_requested and self.document_type != "03":
            raise ValueError("La identificación solicitada por el cliente corresponde a una boleta")
        if self.document_type in {"07", "08"}:
            if not self.original_document_id or not self.reason or len(self.reason) < 5 or self.adjustment_amount is None:
                raise ValueError("Una nota requiere comprobante original, motivo e importe")
        elif self.original_document_id or self.reason or self.reason_code is not None or self.adjustment_amount is not None:
            raise ValueError("Los datos de ajuste corresponden solamente a notas")
        return self


class DocumentInput(PreviewInput):
    preview_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class MailInput(StrictModel):
    email: str = Field(min_length=3, max_length=254)

    @field_validator("email")
    @classmethod
    def email_format(cls, value):
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
            raise ValueError("El correo no tiene un formato válido")
        return value


class SeriesOutput(SeriesInput):
    id: int
    last_number: int


class IssuerSnapshot(StrictModel):
    environment: Literal["mock", "development", "production"]
    ruc: str
    legal_name: str
    address: str
    establishment_code: EstablishmentCode | None = None
    ubigeo: str
    currency: Literal["PEN"]
    tax_regime: Literal["NRUS", "RER", "RMT", "GENERAL"]
    verification_note: str
    default_affectation: Literal["10", "20", "30"]
    default_tax_rate: str
    reduced_rate_verified: bool
    tax_profiles: dict[str, TaxProfile]
    version: int


class IssuerOutput(IssuerSnapshot):
    establishment_code: EstablishmentCode
    id: int
    business_id: int
    branch_id: int
    verified_at: str
    series: list[SeriesOutput]


class CredentialStatus(StrictModel):
    configured: bool
    environment: Literal["development", "production"] | None = None


class BusinessFiscalConnection(StrictModel):
    issuer_id: int
    branch_name: str
    legal_name: str
    ruc: str
    tax_regime: str
    version: int


class SettingsOutput(StrictModel):
    configured: bool
    issuer: IssuerOutput | None
    production_enabled: bool = False
    production_preview_enabled: bool = False
    first_production_accepted_at: str | None = None
    credential_status: CredentialStatus
    business_connections: list[BusinessFiscalConnection] = Field(default_factory=list)
    business_regime_changed: bool = False


class ConceptSnapshot(StrictModel):
    description: str
    gross_amount: str
    discount: str
    net_amount: str
    tax_amount: str
    total: str
    affectation: Literal["10", "20", "30"] | None
    tax_rate: str | None
    order_item_id: int | None
    product_id: int | None
    quantity: str
    unit_price: str


class DocumentSnapshot(StrictModel):
    order_id: int
    order_folio: int | None
    order_version: int
    document_type: Literal["01", "03", "07", "08"]
    issuer: IssuerSnapshot
    customer: CustomerInput
    items: list[ConceptSnapshot]
    subtotal: str
    discount: str
    delivery_fee: str
    taxable_base: str
    tax_amount: str
    total: str
    currency: Literal["PEN"]
    issued_at: str
    series_id: int
    series: str
    environment: Literal["mock", "development", "production"]
    reason: str | None = None
    reason_code: str | None = Field(default=None, pattern=r"^[0-9]{2}$")
    original_document_id: str | None = None
    original_file_name: str | None = None
    original_document_type: Literal["01", "03"] | None = None


class PreviewOutput(StrictModel):
    preview_hash: str
    snapshot: DocumentSnapshot
    issues: list[dict[str, Any]]
    emission_allowed: bool
    environment: Literal["mock", "development", "production"]
    allowed_document_types: list[Literal["01", "03", "07", "08"]]


class ArtifactOutput(StrictModel):
    id: str
    kind: Literal["pdf", "xml", "cdr"]
    format: str
    media_type: str
    download_url: str


class DocumentOutput(StrictModel):
    print_wait_supported: bool = False
    pos_thermal_available: bool = False
    pos_thermal_width_mm: Literal[58, 80] | None = None
    id: str
    order_id: int
    document_type: Literal["01", "03", "07", "08"]
    series: str
    number: int
    file_name: str
    environment: Literal["mock", "development", "production"]
    local_status: Literal["queued", "sending", "unknown", "pending", "accepted", "rejected", "exception", "manual_review"]
    provider_status: Literal["PENDIENTE", "ACEPTADO", "RECHAZADO", "EXCEPCION"] | None
    provider_document_id: str | None
    version: int
    total: str
    currency: Literal["PEN"]
    created_at: str
    faults: list[Any]
    notes: list[Any]
    artifacts: list[ArtifactOutput]
    snapshot: DocumentSnapshot


class DocumentsOutput(StrictModel):
    items: list[DocumentOutput]
    limit: int
    offset: int


class LocalMailOutput(StrictModel):
    status: Literal["spooled_local"]
    delivery_confirmed: Literal[False]
    message_reference: str


class FiscalError(StrictModel):
    detail: str
    code: str
