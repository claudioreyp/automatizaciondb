"""Documented APISUNAT REST transport. HTTP success is never tax acceptance."""
from dataclasses import dataclass
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
from http.client import HTTPException, HTTPSConnection
from http.cookiejar import CookieJar, DefaultCookiePolicy
import re
import textwrap
from typing import Any
from urllib.parse import urlencode, urlsplit
import httpx
from .config import FiscalSettings, PILOT_RUC
from .security import ProviderCredentials, sanitize

BASE_URL = "https://back.apisunat.com"
PROVIDER_STATES = {"PENDIENTE", "ACEPTADO", "RECHAZADO", "EXCEPCION"}
PDF_FORMATS = {"A4", "A5", "ticket58mm", "ticket80mm"}


class _RejectProviderCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False


def pilot_http_client() -> httpx.Client:
    """Keep only TLS connections between pilot jobs. Credentials belong to each request."""
    return httpx.Client(timeout=httpx.Timeout(30, connect=10), follow_redirects=False, trust_env=False,
                        limits=httpx.Limits(max_connections=2, max_keepalive_connections=2, keepalive_expiry=15),
                        cookies=CookieJar(policy=_RejectProviderCookies()))


class ProviderError(Exception):
    def __init__(self, code: str, *, retryable=False, outcome_unknown=False, not_sent=False, provider_response=None,
                 retry_at: datetime | None = None):
        super().__init__(code)
        self.code, self.retryable = code, retryable
        self.outcome_unknown, self.not_sent = outcome_unknown, not_sent
        self.provider_response = provider_response
        self.retry_at = retry_at


def _rate_limit_until(header: str):
    now = datetime.now(timezone.utc)
    if header.isascii() and header.isdecimal():
        try:
            return now + timedelta(seconds=int(header))
        except (ValueError, OverflowError):
            return datetime.max.replace(tzinfo=timezone.utc)
    try:
        date = parsedate_to_datetime(header)
        if date.tzinfo is not None:
            return max(now, date)
    except (ValueError, TypeError, OverflowError):
        pass
    return now + timedelta(seconds=5)


@dataclass(frozen=True)
class BillSubmission:
    document_id: str
    status: str


def private_get(url: str, limit: int) -> httpx.Response:
    """A bounded HTTPS GET for document links and query secrets, without URL logging."""
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.port not in {None, 443}:
        raise ProviderError("PROVIDER_URL_NOT_ALLOWED")
    with closing(HTTPSConnection(parsed.hostname, timeout=30)) as connection:
        connection.set_debuglevel(0)
        try:
            connection.request("GET", parsed.path + ("?" + parsed.query if parsed.query else ""))
            reply = connection.getresponse()
            content = reply.read(limit + 1)
            if len(content) > limit:
                raise ProviderError("PROVIDER_RESPONSE_TOO_LARGE")
            retry_after = reply.getheader("Retry-After") if reply.status == 429 else None
            return httpx.Response(reply.status, headers={"Retry-After": retry_after} if retry_after else {},
                                  content=content)
        except (HTTPException, OSError):
            raise ProviderError("PROVIDER_READ_FAILED", retryable=True) from None


class ApiSunatClient:
    def __init__(self, credentials: ProviderCredentials, *, client: httpx.Client | None = None,
                 settings: FiscalSettings | None = None, issuer_ruc: str | None = None):
        self.credentials = credentials
        self.settings = settings or FiscalSettings.from_env()
        self.issuer_ruc = PILOT_RUC if self.settings.production_scope else issuer_ruc
        # Tests must inject a MockTransport client. No implicit retries exist here.
        self.client = client

    def _request(self, method: str, path: str, *, sending=False, **kwargs) -> httpx.Response:
        self.settings.require_enabled()
        production = self.credentials.environment == "production"
        if not self.settings.commercial and production != bool(self.settings.production_scope):
            raise ProviderError("FISCAL_PRODUCTION_DISABLED", not_sent=True)
        if self.settings.commercial and not production and path != "/personas/lastDocument":
            raise ProviderError("FISCAL_DEVELOPMENT_READ_ONLY", not_sent=True)
        mocked = self.client is not None and isinstance(getattr(self.client, "_transport", None), httpx.MockTransport)
        if not production and not (self.settings.commercial or self.settings.development_network_allowed or mocked):
            raise ProviderError("FISCAL_DEVELOPMENT_NETWORK_DISABLED", not_sent=True)
        try:
            if method == "GET" and path == "/documents/getAll" and not mocked:
                response = private_get(BASE_URL + path + "?" + urlencode(kwargs["params"]), 4 * 1024 * 1024)
            elif self.client is not None:
                response = self.client.request(method, BASE_URL + path, **kwargs)
            else:
                with httpx.Client(timeout=httpx.Timeout(30, connect=10), follow_redirects=False,
                                  trust_env=False) as client:
                    response = client.request(method, BASE_URL + path, **kwargs)
            if response.status_code in {301, 302, 303, 307, 308}:
                # The documented PDF endpoint redirects to this provider host
                # in the verified development response. Never forward tokens,
                # follow arbitrary locations, or redirect a send operation.
                pdf = re.fullmatch(r"/documents/([A-Za-z0-9_-]{6,100})/getPDF/(A4|A5|ticket58mm|ticket80mm)/([0-9]{11}-(?:01|03|07|08)-[FB][A-Z0-9]{3}-[0-9]{8})\.pdf", path)
                location = response.headers.get("location", "")
                target = urlsplit(location)
                target_format = {"ticket58mm": "58mm", "ticket80mm": "80mm"}.get(pdf[2], pdf[2]) if pdf else None
                if (sending or method != "GET" or not pdf or kwargs
                        or target.scheme != "https" or target.hostname != "pdf.apisunat.com"
                        or target.port not in {None, 443} or target.username or target.password
                        or target.query or target.fragment
                        or target.path != f"/{pdf[1]}/{target_format}/{pdf[3]}.PDF"):
                    raise ProviderError("PROVIDER_REDIRECT_NOT_ALLOWED")
                if self.client is not None:
                    response = self.client.get(location, follow_redirects=False)
                else:
                    with httpx.Client(timeout=httpx.Timeout(30, connect=10), follow_redirects=False,
                                      trust_env=False) as client:
                        response = client.get(location)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise ProviderError("CONNECTION_FAILED", retryable=True, not_sent=True) from None
        except httpx.TimeoutException:
            raise ProviderError("REQUEST_TIMEOUT", retryable=not sending, outcome_unknown=sending) from None
        except httpx.RemoteProtocolError:
            raise ProviderError("PROVIDER_PROTOCOL_ERROR", outcome_unknown=sending) from None
        except httpx.TransportError:
            raise ProviderError("TRANSPORT_FAILED", retryable=not sending, outcome_unknown=sending) from None
        except ValueError:
            raise ProviderError("PROVIDER_REDIRECT_NOT_ALLOWED") from None
        if response.status_code in {401, 403}:
            raise ProviderError("AUTHENTICATION_FAILED", not_sent=sending)
        if response.status_code == 429:
            # No provider guarantee that a send error had no effect: reconcile sends.
            raise ProviderError("PROVIDER_RATE_LIMIT", retryable=not sending, outcome_unknown=sending,
                                retry_at=_rate_limit_until(response.headers.get("retry-after", "").strip()))
        if response.status_code >= 500:
            raise ProviderError("PROVIDER_UNAVAILABLE", retryable=not sending, outcome_unknown=sending)
        if response.status_code != 200:
            try:
                details = sanitize(response.json(), (self.credentials.persona_token,))
            except (ValueError, UnicodeDecodeError):
                details = {"http_status": response.status_code}
            raise ProviderError("PROVIDER_REQUEST_REJECTED", not_sent=sending, provider_response=details)
        return response

    def _json(self, method, path, *, sending=False, **kwargs):
        response = self._request(method, path, sending=sending, **kwargs)
        try:
            value = response.json()
        except (ValueError, UnicodeDecodeError):
            raise ProviderError("INVALID_PROVIDER_RESPONSE", outcome_unknown=sending) from None
        return sanitize(value, (self.credentials.persona_token,))

    def check_connection(self, document_type: str, series: str):
        _series(document_type, series)
        value = self._json("POST", "/personas/lastDocument", json={
            "personaId": self.credentials.persona_id, "personaToken": self.credentials.persona_token,
            "type": document_type, "serie": series})
        if not isinstance(value, dict) or value.get("production") is not (self.credentials.environment == "production"):
            raise ProviderError("PROVIDER_ENVIRONMENT_MISMATCH" if self.credentials.environment == "production"
                                else "PROVIDER_ENVIRONMENT_NOT_DEVELOPMENT", not_sent=True)
        if value.get("personaId") != self.credentials.persona_id or value.get("type") != document_type or value.get("serie") != series:
            raise ProviderError("PROVIDER_IDENTITY_MISMATCH", not_sent=True)
        if self.issuer_ruc and value.get("ruc") is not None and str(value["ruc"]) != self.issuer_ruc:
            raise ProviderError("PROVIDER_IDENTITY_MISMATCH", not_sent=True)
        # Preserve the provider's exact empty-history response; it does not prove a series is unused.
        no_last_number = "lastNumber" in value and value["lastNumber"] is None and value.get("suggestedNumber") == "00000001"
        reported_number = all(isinstance(value.get(key), str) and re.fullmatch(r"\d{8}", value[key])
                              for key in ("lastNumber", "suggestedNumber"))
        if not no_last_number and not reported_number:
            raise ProviderError("INVALID_NUMBERING_RESPONSE", not_sent=True)
        return {**value, "numbering_state": "no_last_number_reported" if no_last_number else "number_reported"}

    def send_bill(self, file_name: str, document_body: dict[str, Any], *, contract_verified=False,
                  customer_email: str | None = None) -> BillSubmission:
        if self.settings.commercial and self.credentials.environment != "production":
            raise ProviderError("FISCAL_DEVELOPMENT_READ_ONLY", not_sent=True)
        match = re.fullmatch(r"(\d{11})-(01|03|07|08)-([FB][A-Z0-9]{3})-(\d{8})", file_name)
        if not match or int(match[4]) < 1 or not document_body or type(document_body) is not dict:
            raise ProviderError("INVALID_BILL_REQUEST", not_sent=True)
        if self.credentials.environment == "production" and (
                not self.settings.production_issuance_enabled or not self.settings.hosted
                or match[1] != self.issuer_ruc or match[2] not in {"01", "03"}):
            raise ProviderError("FISCAL_PRODUCTION_SEND_DISABLED", not_sent=True)
        if not contract_verified:
            raise ProviderError("CONTRACT_UNVERIFIED", not_sent=True)
        try:
            numbering = self.check_connection(match[2], match[3])
        except ProviderError as error:
            # Only lastDocument was attempted; the bill has not been submitted.
            error.not_sent = True
            raise
        requested_number = int(match[4])
        last_number = numbering["lastNumber"]
        if ((last_number is not None and requested_number <= int(last_number))
                or requested_number < int(numbering["suggestedNumber"])):
            # Preserve the local reservation for review, never move its number or
            # knowingly submit a number the provider has already passed. This
            # read is not an atomic reservation: the series must stay exclusive.
            raise ProviderError("PROVIDER_NUMBERING_CONFLICT", not_sent=True)
        # A higher local number is allowed: previous durable reservations may
        # leave gaps. The provider's suggestion never authorizes reusing them.
        payload = {"personaId": self.credentials.persona_id, "personaToken": self.credentials.persona_token,
                   "fileName": file_name, "documentBody": document_body}
        if customer_email:
            payload["customerEmail"] = customer_email
        value = self._json("POST", "/personas/v1/sendBill", sending=True, json=payload)
        if not isinstance(value, dict) or value.get("status") != "PENDIENTE" or not _valid_id(value.get("documentId")):
            raise ProviderError("INVALID_SUBMISSION_RESPONSE", outcome_unknown=True)
        return BillSubmission(value["documentId"], "PENDIENTE")

    def get_by_id(self, document_id: str):
        _document_id(document_id)
        value = self._json("GET", f"/documents/{document_id}/getById")
        self.validate_document(value)
        return value

    def validate_document(self, value):
        if not isinstance(value, dict) or value.get("status") not in PROVIDER_STATES:
            raise ProviderError("INVALID_DOCUMENT_RESPONSE")
        if value.get("production") is not (self.credentials.environment == "production") or value.get("personaId") != self.credentials.persona_id:
            raise ProviderError("PROVIDER_IDENTITY_MISMATCH")
        if not isinstance(value.get("fileName"), str) or not re.fullmatch(r"\d{11}-(01|03|07|08)-[FB][A-Z0-9]{3}-\d{8}", value["fileName"]):
            raise ProviderError("INVALID_DOCUMENT_RESPONSE")
        if self.credentials.environment == "production" and (
                not self.issuer_ruc or not value["fileName"].startswith(self.issuer_ruc + "-")):
            raise ProviderError("PROVIDER_DOCUMENT_MISMATCH")
        if any(not isinstance(value.get(field, []), list) for field in ("faults", "notes")):
            raise ProviderError("INVALID_DOCUMENT_RESPONSE")
        if value.get("type") is not None and value["type"] != value["fileName"].split("-")[1]:
            raise ProviderError("PROVIDER_DOCUMENT_MISMATCH")

    def find_documents(self, document_type: str, series: str, number: int):
        _series(document_type, series)
        if type(number) is not int or not 1 <= number <= 99999999:
            raise ProviderError("INVALID_NUMBER")
        value = self._json("GET", "/documents/getAll", params={"personaId": self.credentials.persona_id,
            "personaToken": self.credentials.persona_token, "type": document_type, "serie": series,
            "number": f"{number:08d}", "limit": 100, "skip": 0})
        if not isinstance(value, list):
            raise ProviderError("INVALID_RECONCILIATION_RESPONSE")
        for document in value:
            self.validate_document(document)
        return value

    def get_pdf(self, document_id: str, format: str, file_name: str):
        _document_id(document_id)
        if format not in PDF_FORMATS or not re.fullmatch(r"\d{11}-(01|03|07|08)-[FB][A-Z0-9]{3}-\d{8}", file_name):
            raise ProviderError("INVALID_PDF_REQUEST")
        if self.credentials.environment == "production" and (
                not self.issuer_ruc or not file_name.startswith(self.issuer_ruc + "-")):
            raise ProviderError("PROVIDER_DOCUMENT_MISMATCH")
        response = self._request("GET", f"/documents/{document_id}/getPDF/{format}/{file_name}.pdf")
        if not response.content.startswith(b"%PDF-") or len(response.content) > self.settings.max_artifact_bytes:
            raise ProviderError("INVALID_PDF_RESPONSE")
        return response.content


def _valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{6,100}", value) is not None


def _document_id(value):
    if not _valid_id(value):
        raise ProviderError("INVALID_DOCUMENT_ID")


def _series(document_type, series):
    if document_type not in {"01", "03", "07", "08"} or not isinstance(series, str) or not re.fullmatch(r"[FB][A-Z0-9]{3}", series):
        raise ProviderError("INVALID_SERIES")


class MockApiSunatClient:
    """Offline practice, not APISUNAT validation or a real tax document."""
    def __init__(self, snapshot=None, file_name="", outcome="ACEPTADO"):
        self.snapshot, self.file_name, self.outcome = snapshot or {}, file_name, outcome

    def send_bill(self, file_name, document_body, **kwargs):
        self.file_name = file_name
        return BillSubmission("mock_" + hashlib.sha256(file_name.encode()).hexdigest()[:24], "PENDIENTE")

    def get_by_id(self, document_id):
        return {"status": self.outcome, "fileName": self.file_name, "production": False,
                "faults": [] if self.outcome == "ACEPTADO" else [{"code": "MOCK_REJECTION"}],
                "notes": ["SIMULACION LOCAL: SIN VALOR TRIBUTARIO"]}

    def find_documents(self, document_type, series, number):
        return []  # Cannot prove absence or recover any supposedly lost response.

    def get_pdf(self, document_id, format, file_name):
        if format not in PDF_FORMATS:
            raise ProviderError("INVALID_PDF_REQUEST")
        width, height = {"A4": (595, 842), "A5": (420, 595), "ticket58mm": (164, 800), "ticket80mm": (227, 800)}[format]
        font_size = 8 if width < 250 else 10
        leading, margin = font_size + 4, 12 if width < 250 else 30
        columns = max(20, int((width - margin * 2) / (font_size * .55)))
        snapshot = self.snapshot
        issuer, customer = snapshot.get("issuer", {}), snapshot.get("customer", {})
        kind = {"01": "FACTURA", "03": "BOLETA", "07": "NOTA DE CREDITO", "08": "NOTA DE DEBITO"}.get(snapshot.get("document_type"), "COMPROBANTE")
        lines = ["SIMULACION LOCAL", "SIN VALOR TRIBUTARIO", kind, file_name,
                 str(issuer.get("legal_name", "Emisor de prueba")), "RUC: " + str(issuer.get("ruc", "No configurado")),
                 "Fecha: " + str(snapshot.get("issued_at", "")), "Cliente: " + str(customer.get("name") or "Consumidor final")]
        if customer.get("document_number"):
            lines.append(f"{customer.get('document_type', '')}: {customer['document_number']}")
        lines.append("-" * min(columns, 50))
        for item in snapshot.get("items", []):
            lines.append(f"{item.get('quantity', '1')} x {item.get('description', 'Concepto')}    {item.get('total', '0.00')}")
        lines.extend(["-" * min(columns, 50), "Descuento: " + str(snapshot.get("discount", "0.00"))])
        if issuer.get("tax_regime") != "NRUS":
            lines.extend(["Base gravada: " + str(snapshot.get("taxable_base", "0.00")),
                          "Impuesto: " + str(snapshot.get("tax_amount", "0.00"))])
        lines.extend(["TOTAL " + str(snapshot.get("currency", "PEN")) + " " + str(snapshot.get("total", "0.00")),
            "No enviado a APISUNAT ni SUNAT."])
        wrapped = [part for line in lines for part in (textwrap.wrap(line.replace('\n', ' ').replace('\r', ' '), columns) or [""])]
        capacity = int((height - margin * 2) / leading)
        pages = [wrapped[start:start + capacity] for start in range(0, len(wrapped), capacity)]
        objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
                   f"<< /Type /Pages /Kids [{' '.join(f'{4 + i * 2} 0 R' for i in range(len(pages)))}] /Count {len(pages)} >>".encode(),
                   b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"]
        for index, page in enumerate(pages):
            page_id = 4 + index * 2
            operators = [f"BT /F1 {font_size} Tf {leading} TL {margin} {height-margin-leading} Td".encode()]
            for line in page:
                escaped = b"".join((f"\\{byte:03o}".encode() if byte < 32 or byte >= 127 or byte in (40, 41, 92) else bytes([byte]))
                    for byte in line.encode("cp1252", "replace"))
                operators.append(b"(" + escaped + b") Tj T*")
            operators.append(b"ET")
            stream = b"\n".join(operators)
            objects.extend([f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] /Resources << /Font << /F1 3 0 R >> >> /Contents {page_id+1} 0 R >>".encode(),
                b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream"])
        result, offsets = b"%PDF-1.4\n", [0]
        for index, obj in enumerate(objects, 1):
            offsets.append(len(result))
            result += str(index).encode() + b" 0 obj\n" + obj + b"\nendobj\n"
        xref = len(result)
        result += f"xref\n0 {len(objects)+1}\n0000000000 65535 f \n".encode()
        result += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets[1:])
        return result + f"trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
