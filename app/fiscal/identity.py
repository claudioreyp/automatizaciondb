"""Exact, scoped identity suggestions for the local point of sale."""
from threading import Lock
from time import monotonic
from typing import Literal
import re

from fastapi import HTTPException
from pydantic import Field, model_validator
from sqlalchemy import select

from .config import FiscalSettings
from .dni_provider import lookup_provider_name
from .models import FiscalDocument
from .padron import lookup_ruc
from .schemas import StrictModel
from .service import issuer_for


class IdentityInput(StrictModel):
    usage: Literal["issuer", "buyer"]
    document_type: Literal["DNI", "RUC"]
    document_number: str = Field(pattern=r"^[0-9]{8}([0-9]{3})?$")
    order_id: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def valid_context(self):
        if len(self.document_number) != (11 if self.document_type == "RUC" else 8):
            raise ValueError("Revisa la cantidad de dígitos del documento.")
        if self.usage == "issuer" and (self.document_type != "RUC" or self.order_id is not None):
            raise ValueError("La consulta del emisor requiere su RUC.")
        if self.usage == "buyer" and self.order_id is None:
            raise ValueError("Selecciona el pedido para consultar al cliente.")
        return self


class IdentityOutput(StrictModel):
    status: Literal["found", "not_found", "ambiguous", "unavailable"]
    name: str | None
    source: Literal["sunat_padron", "restaurant_history", "apisunat"]
    source_date: str | None


# The local POS serves each business on one API process. No personal data are used as keys.
_windows: dict[tuple, tuple[float, int]] = {}
_window_lock = Lock()


def limit_lookups(user):
    key = (user.business_id, user.branch_id, user.staff_member_id, user.device_id)
    now = monotonic()
    with _window_lock:
        expired = [key for key, (end, _) in _windows.items() if end <= now]
        for old in expired:
            del _windows[old]
        end, count = _windows.get(key, (now + 60, 0))
        if count >= 40:
            raise HTTPException(429, "Espera un momento para volver a consultar.",
                                headers={"Retry-After": str(max(1, int(end - now) + 1))})
        _windows[key] = (end, count + 1)


_PLACEHOLDERS = {"-", "cliente sin nombre", "cliente de mostrador", "público en general",
                 "publico en general", "consumidor final", "sin nombre", "cliente general"}


def lookup_buyer_ruc(db, user, number: str) -> dict:
    local = lookup_ruc(number)
    if local["status"] not in {"unavailable", "not_found"}:
        return local
    settings = FiscalSettings.from_env()
    if not settings.allows_scope(user.business_id, user.branch_id):
        return local
    issuer = issuer_for(db, user)
    if not settings.matches_issuer(issuer):
        return local
    return lookup_provider_name(db, issuer, number, settings, "RUC")


def lookup_dni(db, user, number: str) -> dict:
    result = {"source": "restaurant_history", "name": None, "source_date": None, "status": "not_found"}
    issuer = issuer_for(db, user)
    if issuer is None:
        return result
    customer = FiscalDocument.snapshot["customer"]
    names = select(customer["name"].as_string()).where(
        FiscalDocument.business_id == user.business_id, FiscalDocument.branch_id == user.branch_id,
        FiscalDocument.environment == issuer.environment, FiscalDocument.issuer_id == issuer.id,
        FiscalDocument.document_type.in_(("01", "03")), FiscalDocument.local_status == "accepted",
        FiscalDocument.provider_status == "ACEPTADO",
        customer["document_type"].as_string() == "DNI",
        customer["document_number"].as_string() == number,
    ).distinct()
    found = None
    for candidate in db.scalars(names):
        name = " ".join((candidate or "").split())
        if not name or name.casefold() in _PLACEHOLDERS or not re.search(r"[^\W\d_]", name):
            continue
        if found is not None and found.casefold() != name.casefold():
            return {**result, "status": "ambiguous"}
        found = name
    if found:
        return {**result, "name": found, "status": "found"}
    if issuer.environment in {"development", "production"}:
        settings = FiscalSettings.from_env()
        if settings.enabled:
            return lookup_provider_name(db, issuer, number, settings, "DNI")
    return result
