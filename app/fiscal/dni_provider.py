"""Private, read-only DNI lookup used by APISUNAT's published v0.2.1 widget."""
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
import json
import logging
import re
from urllib.parse import urlencode, urlsplit

from httpx import Client
from sqlalchemy import select

from .config import FiscalSettings
from .models import FiscalSeries
from .security import CredentialVault, production_credentials
from .transport import BASE_URL, ApiSunatClient, ProviderError

logger = logging.getLogger(__name__)


def _remote_name(credentials, number):
    # This provider contract puts the token in the query. http.client does not
    # log URLs, use ambient proxies, or follow redirects. Keep debug output off.
    query = urlencode({"dni": number, "personaToken": credentials.persona_token})
    path = f"/personas/{credentials.persona_id}/getDNI?{query}"
    with closing(HTTPSConnection(urlsplit(BASE_URL).hostname, timeout=3.5)) as connection:
        connection.set_debuglevel(0)
        connection.request("GET", path, headers={"Content-Type": "application/json", "Cache-Control": "no-store"})
        response = connection.getresponse()
        if response.status != 200:
            logger.warning("APISUNAT_DNI_HTTP_%d", response.status)
            return None
        raw = response.read(65537)
    if len(raw) > 65536:
        logger.warning("APISUNAT_DNI_OVERSIZE")
        return None
    value = json.loads(raw)
    if isinstance(value, dict) and value.get("error"):
        logger.warning("APISUNAT_DNI_PROVIDER_ERROR")
        return None
    if isinstance(value, dict) and value.get("success") is False:
        logger.warning("APISUNAT_DNI_NEGATIVE_RESPONSE")
        return None
    if not isinstance(value, dict) or value.get("success") is not True or not isinstance(value.get("data"), dict):
        logger.warning("APISUNAT_DNI_UNEXPECTED_RESPONSE")
        return None
    data = value["data"]
    parts = []
    for key in ("nombre", "apellido_paterno", "apellido_materno"):
        part = data.get(key)
        if part is None or part == "":
            continue
        if not isinstance(part, str) or not part.isprintable():
            logger.warning("APISUNAT_DNI_INVALID_NAME")
            return None
        parts.append(part.strip())
    name = " ".join(" ".join(parts).split())
    if len(name) > 180 or not any(c.isalpha() for c in name) or credentials.persona_token in name:
        logger.warning("APISUNAT_DNI_INVALID_NAME")
        return None
    return name


def lookup_new_dni(db, issuer, number, settings: FiscalSettings):
    result = {"status": "unavailable", "source": "apisunat", "name": None, "source_date": None}
    production = issuer.environment == "production"
    allowed = (settings.matches_issuer(issuer) if production else (
        issuer.environment == "development" and not settings.production_scope and settings.development_network_allowed))
    if not settings.enabled or not allowed or not re.fullmatch(r"[0-9]{8}", number):
        return result
    series = db.scalar(select(FiscalSeries.series).where(
        FiscalSeries.issuer_id == issuer.id, FiscalSeries.environment == issuer.environment,
        FiscalSeries.ruc == issuer.ruc, FiscalSeries.document_type == "03", FiscalSeries.enabled.is_(True),
    ).order_by(FiscalSeries.id).limit(1))
    if not series:
        logger.warning("APISUNAT_DNI_MISSING_SERIES")
        return result
    stage = "CREDENTIAL"
    try:
        if production:
            credentials = production_credentials(issuer.provider_persona_id)
        else:
            credentials = CredentialVault(settings.root, settings.key_file).load(issuer.business_id, issuer.branch_id)
            if credentials.environment != "development" or not credentials.persona_token.startswith("DEV_"):
                logger.warning("APISUNAT_DNI_NON_DEVELOPMENT_CREDENTIAL")
                return result
        # Confirm the provider's company, environment and series before sending a DNI.
        stage = "PREFLIGHT"
        with Client(timeout=2.5, follow_redirects=False, trust_env=False) as client:
            ApiSunatClient(credentials, client=client, settings=settings).check_connection("03", series)
        stage = "LOOKUP"
        name = _remote_name(credentials, number)
    except (OSError, HTTPException):
        logger.warning("APISUNAT_DNI_%s_TRANSPORT_FAILURE", stage)
        return result
    except (ValueError, ProviderError, RecursionError):
        logger.warning("APISUNAT_DNI_%s_FAILURE", stage)
        return result
    return {**result, "status": "found", "name": name} if name else result
