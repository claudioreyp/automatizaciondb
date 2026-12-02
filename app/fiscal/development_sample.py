"""Read-only sample for a restaurant's verified Development link."""
from decimal import Decimal

from sqlalchemy import select

from .models import FiscalSeries
from .security import issuer_credentials
from .service import allowed_types, amount, calculate_line, fail, issuer_for, sale_tax_profile


def build_sample(db, user, settings, document_type="03"):
    if not settings.commercial or not settings.allows_scope(user.business_id, user.branch_id):
        fail("FISCAL_SCOPE_INVALID", "Revisa la sucursal del perfil fiscal.", 403)
    issuer = issuer_for(db, user)
    if not issuer or document_type not in allowed_types(issuer):
        fail("DEVELOPMENT_SAMPLE_UNAVAILABLE", "Verifica el régimen y el tipo de comprobante de la muestra.")
    try:
        issuer_credentials(issuer, "development")
    except ValueError:
        fail("DEVELOPMENT_LINK_REQUIRED", "Vincula las credenciales de Desarrollo de esta sucursal.")
    series = db.scalar(select(FiscalSeries.series).where(FiscalSeries.issuer_id == issuer.id,
        FiscalSeries.ruc == issuer.ruc, FiscalSeries.environment == "development",
        FiscalSeries.document_type == document_type, FiscalSeries.enabled.is_(True)))
    if not series:
        fail("DEVELOPMENT_SERIES_REQUIRED", "Verifica la serie de Desarrollo para este comprobante.")
    lines = [calculate_line("Menú de muestra", Decimal(10), Decimal(0), sale_tax_profile(issuer, "default"),
                            quantity="1.000")]
    if issuer.tax_regime == "NRUS" or "delivery" in issuer.tax_profiles:
        lines.append(calculate_line("Servicio de entrega", Decimal(5), Decimal(0), sale_tax_profile(issuer, "delivery"),
                                    quantity="1.000"))
    return {"environment": "development", "label": "Muestra de Desarrollo · sin validez tributaria",
            "document_type": document_type, "series": series, "currency": issuer.currency,
            "issuer": {"ruc": issuer.ruc, "legal_name": issuer.legal_name},
            "customer": {"name": "Cliente de muestra", "document_type": "RUC" if document_type == "01" else None,
                         "document_number": "00000000000" if document_type == "01" else None},
            "items": lines, "taxable_base": amount(sum(Decimal(line["net_amount"]) for line in lines if line["affectation"] == "10")),
            "tax_amount": amount(sum(Decimal(line["tax_amount"]) for line in lines)),
            "total": amount(sum(Decimal(line["total"]) for line in lines))}
