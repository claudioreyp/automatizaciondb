"""Immutable private fiscal artifacts and an offline mail outbox."""
import hashlib
import json
from pathlib import Path
import re
from email.message import EmailMessage
from urllib.parse import urlsplit
import httpx
from .security import private_write_new
from .transport import ProviderError, private_get


class ArtifactStore:
    def __init__(self, root: Path, max_bytes=20 * 1024 * 1024):
        self.root = Path(root).resolve() / "artifacts"
        self.max_bytes = max_bytes

    def put(self, business_id, branch_id, document_id, kind, content: bytes, format=""):
        if type(business_id) is not int or type(branch_id) is not int or min(business_id, branch_id) < 1:
            raise ValueError("INVALID_ARTIFACT_SCOPE")
        if not re.fullmatch(r"[A-Za-z0-9_-]{6,100}", document_id) or kind not in {"xml", "cdr", "pdf"}:
            raise ValueError("INVALID_ARTIFACT_NAME")
        if format not in {"", "A4", "A5", "ticket58mm", "ticket80mm"}:
            raise ValueError("INVALID_ARTIFACT_FORMAT")
        if not isinstance(content, bytes) or not content or len(content) > self.max_bytes:
            raise ValueError("INVALID_ARTIFACT_SIZE")
        digest = hashlib.sha256(content).hexdigest()
        relative = Path(f"b{business_id}-s{branch_id}") / document_id / f"{kind}-{format or 'original'}-{digest}"
        target = self._resolve(relative)
        try:
            private_write_new(target, content)
        except FileExistsError:
            if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                raise ValueError("ARTIFACT_INTEGRITY_ERROR") from None
        return {"storage_path": relative.as_posix(), "sha256": digest, "byte_size": len(content)}

    def _resolve(self, relative):
        value = Path(relative)
        if value.is_absolute() or ".." in value.parts:
            raise ValueError("INVALID_ARTIFACT_PATH")
        target = (self.root / value).resolve()
        if not target.is_relative_to(self.root):
            raise ValueError("INVALID_ARTIFACT_PATH")
        return target

    def read(self, relative_path, expected_sha256):
        path = self._resolve(relative_path)
        if path.stat().st_size > self.max_bytes:
            raise ValueError("INVALID_ARTIFACT_SIZE")
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != expected_sha256:
            raise ValueError("ARTIFACT_INTEGRITY_ERROR")
        return content


def read_artifact(record, settings):
    if record.storage_path == "postgres":
        content = record.content
        if (not content or len(content) != record.byte_size or len(content) > settings.max_artifact_bytes
                or hashlib.sha256(content).hexdigest() != record.sha256):
            raise ValueError("ARTIFACT_INTEGRITY_ERROR")
        return content
    if settings.production_scope:
        raise ValueError("INVALID_PRODUCTION_ARTIFACT")
    return ArtifactStore(settings.root, settings.max_artifact_bytes).read(record.storage_path, record.sha256)


def download_provider_artifact(url: str, *, allowed_hosts, max_bytes=20 * 1024 * 1024, client=None):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in allowed_hosts or parsed.username or parsed.password or parsed.port not in {None, 443}:
        raise ProviderError("ARTIFACT_HOST_NOT_ALLOWED")
    if client is None:
        response = private_get(url, max_bytes)
        if response.status_code != 200:
            raise ProviderError("ARTIFACT_DOWNLOAD_FAILED", retryable=response.status_code >= 500)
        if not response.content:
            raise ProviderError("ARTIFACT_EMPTY")
        return response.content
    try:
        with client.stream("GET", url) as response:
            if response.status_code != 200:
                raise ProviderError("ARTIFACT_DOWNLOAD_FAILED", retryable=response.status_code >= 500)
            content = bytearray()
            for part in response.iter_bytes():
                content.extend(part)
                if len(content) > max_bytes:
                    raise ProviderError("ARTIFACT_TOO_LARGE")
            if not content:
                raise ProviderError("ARTIFACT_EMPTY")
            return bytes(content)
    except httpx.HTTPError:
        raise ProviderError("ARTIFACT_DOWNLOAD_FAILED", retryable=True) from None


def spool_email(root, *, business_id, branch_id, document_id, email, idempotency_key, pdf):
    """No SMTP connection: practice messages are private .eml files only."""
    if not re.fullmatch(r"[^\s@\r\n]+@[^\s@\r\n]+\.[^\s@\r\n]+", email) or len(email) > 254:
        raise ValueError("INVALID_EMAIL")
    digest = hashlib.sha256(json.dumps([business_id, branch_id, document_id, email, idempotency_key]).encode()).hexdigest()
    path = Path(root).resolve() / "mail-spool" / f"b{int(business_id)}-s{int(branch_id)}" / f"{digest}.eml"
    message = EmailMessage()
    message["To"], message["From"] = email, "practica@localhost.invalid"
    message["Subject"] = "SIMULACION LOCAL - SIN VALOR TRIBUTARIO"
    message["Message-ID"] = f"<{digest}@localhost.invalid>"
    message.set_content("Mensaje de prueba local. No enviado por correo. Adjunto sin valor tributario.")
    message.add_attachment(pdf, maintype="application", subtype="pdf", filename="simulacion.pdf")
    try:
        private_write_new(path, message.as_bytes())
    except FileExistsError:
        pass
    return {"status": "spooled_local", "delivery_confirmed": False, "message_reference": digest}
