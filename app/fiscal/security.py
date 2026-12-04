"""Server-only encrypted credential vault; no secrets in metadata or repr."""
from dataclasses import dataclass, field
import base64
import binascii
import hmac
import json
import os
from pathlib import Path
import re
import csv
import subprocess
from cryptography.fernet import Fernet, InvalidToken


@dataclass(frozen=True)
class ProviderCredentials:
    persona_id: str
    persona_token: str = field(repr=False)
    environment: str = "development"

    def __post_init__(self):
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", self.persona_id):
            raise ValueError("INVALID_PERSONA_ID")
        if not 16 <= len(self.persona_token) <= 2048 or any(c.isspace() for c in self.persona_token):
            raise ValueError("INVALID_PERSONA_TOKEN")
        if self.environment not in {"development", "production"} or (self.environment == "production") != self.persona_token.startswith("PRD_"):
            raise ValueError("FISCAL_PRODUCTION_DISABLED")


def production_credentials(expected_persona_id: str | None) -> ProviderCredentials:
    # The hosting secret manager supplies the replacement token to the web and worker processes.
    persona_id = os.getenv("FISCAL_PILOT_PERSONA_ID")
    if not persona_id or persona_id != expected_persona_id:
        raise ValueError("FISCAL_PRODUCTION_PERSONA_MISMATCH")
    return ProviderCredentials(persona_id, os.getenv("FISCAL_PILOT_PERSONA_TOKEN", ""), "production")


def pilot_link_cipher(issuer) -> Fernet:
    """Bind each encrypted token to its verified issuer, even if a row is copied."""
    try:
        key = base64.b64decode(os.environ["FISCAL_PILOT_LINK_KEY"], altchars=b"-_", validate=True)
        if len(key) != 32:
            raise ValueError
    except (KeyError, ValueError, binascii.Error):
        raise ValueError("FISCAL_LINK_KEY_UNAVAILABLE") from None
    context = f"apisunat-link:v1:{issuer.business_id}:{issuer.branch_id}:{issuer.ruc}:{issuer.provider_persona_id}"
    return Fernet(base64.urlsafe_b64encode(hmac.digest(key, context.encode("ascii"), "sha256")))


def commercial_link_cipher(issuer, environment: str, persona_id: str) -> Fernet:
    try:
        key = base64.b64decode(os.environ["FISCAL_COMMERCIAL_LINK_KEY"], altchars=b"-_", validate=True)
        if len(key) != 32 or environment not in {"production", "development"}:
            raise ValueError
    except (KeyError, ValueError, binascii.Error):
        raise ValueError("FISCAL_LINK_KEY_UNAVAILABLE") from None
    context = f"apisunat:commercial:v1:{environment}:{issuer.business_id}:{issuer.branch_id}:{issuer.ruc}:{persona_id}"
    return Fernet(base64.urlsafe_b64encode(hmac.digest(key, context.encode("ascii"), "sha256")))


def issuer_credentials(issuer, environment: str = "production") -> ProviderCredentials:
    if os.getenv("FISCAL_COMMERCIAL_ENABLED", "").lower() == "true" or environment == "development":
        production = environment == "production"
        if production and getattr(issuer, "shared_issuer_id", None) is not None:
            source = issuer.shared_issuer
            if (source is None or source.id == issuer.id or source.shared_issuer_id is not None
                    or source.business_id != issuer.business_id or source.ruc != issuer.ruc
                    or source.environment != "production" or source.provider_persona_id != issuer.provider_persona_id):
                raise ValueError("FISCAL_LINK_CREDENTIAL_UNAVAILABLE")
            issuer = source
        persona = issuer.provider_persona_id if production else issuer.development_persona_id
        encrypted = issuer.provider_token_ciphertext if production else issuer.development_token_ciphertext
        if not persona or not encrypted:
            raise ValueError("FISCAL_LINK_CREDENTIAL_UNAVAILABLE")
        try:
            token = commercial_link_cipher(issuer, environment, persona).decrypt(encrypted).decode("ascii")
            return ProviderCredentials(persona, token, environment)
        except (InvalidToken, ValueError):
            raise ValueError("FISCAL_LINK_CREDENTIAL_UNAVAILABLE") from None
    if issuer.provider_token_ciphertext is None:
        return production_credentials(issuer.provider_persona_id)
    try:
        token = pilot_link_cipher(issuer).decrypt(issuer.provider_token_ciphertext).decode("ascii")
        return ProviderCredentials(issuer.provider_persona_id, token, "production")
    except (InvalidToken, ValueError):
        raise ValueError("FISCAL_LINK_CREDENTIAL_UNAVAILABLE") from None


def private_write_new(path: Path, content: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        if os.name == "nt":
            # Apply the current Windows user's explicit ACL before any secret is written.
            system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
            try:
                identity = subprocess.run([str(system32 / "whoami.exe"), "/user", "/fo", "csv", "/nh"],
                    check=True, capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
                sid = next(csv.reader(identity.stdout.splitlines()))[1]
                if not re.fullmatch(r"S-1-[0-9-]+", sid):
                    raise ValueError("sid")
                subprocess.run([str(system32 / "icacls.exe"), str(path), "/inheritance:r", "/grant:r", f"*{sid}:(F)"],
                    check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
            except (OSError, ValueError, IndexError, StopIteration, subprocess.SubprocessError):
                raise ValueError("PRIVATE_FILE_ACL_FAILED") from None
        output.write(content)
        output.flush()
        os.fsync(output.fileno())


class CredentialVault:
    def __init__(self, root: Path, key_file: Path):
        self.root, self.key_file = Path(root).resolve(), Path(key_file).resolve()
        if self.key_file == self.root or self.key_file.is_relative_to(self.root):
            raise ValueError("KEY_INSIDE_DATA_DIRECTORY")

    def initialize(self):
        if not self.key_file.exists():
            try:
                private_write_new(self.key_file, Fernet.generate_key())
            except FileExistsError:
                pass
        self._cipher()

    def _cipher(self):
        try:
            return Fernet(self.key_file.read_bytes().strip())
        except (OSError, ValueError):
            raise ValueError("FISCAL_KEY_UNAVAILABLE") from None

    def _path(self, business_id: int, branch_id: int):
        if type(business_id) is not int or type(branch_id) is not int or min(business_id, branch_id) < 1:
            raise ValueError("INVALID_CREDENTIAL_SCOPE")
        return self.root / "credentials" / f"b{business_id}-s{branch_id}-development.enc"

    def save(self, business_id: int, branch_id: int, credentials: ProviderCredentials):
        if credentials.environment != "development":
            raise ValueError("FISCAL_DEVELOPMENT_VAULT_ONLY")
        self.initialize()
        payload = {"version": 1, "business_id": business_id, "branch_id": branch_id,
                   "environment": credentials.environment, "persona_id": credentials.persona_id,
                   "persona_token": credentials.persona_token}
        encrypted = self._cipher().encrypt(json.dumps(payload).encode())
        path = self._path(business_id, branch_id)
        temporary = path.with_suffix(".new-" + os.urandom(8).hex())
        private_write_new(temporary, encrypted)
        os.replace(temporary, path)

    def load(self, business_id: int, branch_id: int) -> ProviderCredentials:
        try:
            payload = json.loads(self._cipher().decrypt(self._path(business_id, branch_id).read_bytes()))
            if payload["environment"] != "development" or payload["version"] != 1 or payload["business_id"] != business_id or payload["branch_id"] != branch_id:
                raise ValueError("scope")
            return ProviderCredentials(payload["persona_id"], payload["persona_token"], payload["environment"])
        except (OSError, InvalidToken, KeyError, TypeError, ValueError):
            raise ValueError("FISCAL_CREDENTIAL_UNAVAILABLE") from None

    def metadata(self, business_id: int, branch_id: int):
        try:
            credential = self.load(business_id, branch_id)
            return {"configured": True, "environment": credential.environment}
        except ValueError:
            return {"configured": False, "environment": "development"}


def sanitize(value, secrets=()):
    """Keep audit structure while suppressing tokens, query credentials and long errors."""
    if isinstance(value, dict):
        return {str(key): ("[REDACTED]" if re.search(r"token|authorization|password|secret|clave", str(key), re.I)
                           else sanitize(item, secrets)) for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize(item, secrets) for item in value[:200]]
    if isinstance(value, str):
        result = re.sub(r"([?&]personaToken=)[^&\s]+", r"\1[REDACTED]", value, flags=re.I)
        for secret in secrets:
            if secret:
                result = result.replace(secret, "[REDACTED]")
        return result[:4000]
    return value
