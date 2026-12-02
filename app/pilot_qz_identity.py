"""Persistent printer signer for the dedicated Render pilot. Provision only from its private shell."""
import argparse
import base64
import hmac
import os

from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy import text

from .database import engine
from .fiscal.config import FiscalSettings
from .fiscal.pilot_scope import POS_ORIGIN, check_database, check_scope


def _scope(connection):
    if (os.getenv("RENDER_SERVICE_ID") != "srv-dc671aqjnfac73dshi3g"
            or os.getenv("POS_PUBLIC_BASE_URL") != POS_ORIGIN
            or FiscalSettings.from_env().production_scope != (1, 1)):
        raise ValueError("Wrong pilot service")
    check_database(connection)
    check_scope(connection, allow_empty=False)


def _cipher(secret: SecretStr) -> Fernet:
    raw = base64.b64decode(secret.get_secret_value(), altchars=b"-_", validate=True)
    if len(raw) != 32:
        raise ValueError("Dedicated wrapping secret required")
    key = hmac.digest(raw, b"escalar-fiscal-piloto-api/qz/identity/v1", "sha256")
    return Fernet(base64.urlsafe_b64encode(key))


def _read(connection, cipher):
    row = connection.execute(text(
        "SELECT sha256, certificate, encrypted_key FROM escalar_qz.identity WHERE singleton"
    )).one()
    cert = x509.load_pem_x509_certificate(row.certificate.encode("ascii"))
    fingerprint = cert.fingerprint(hashes.SHA256()).hex()
    if not hmac.compare_digest(fingerprint, row.sha256):
        raise ValueError("Stored public fingerprint mismatch")
    return row.certificate, cipher.decrypt(bytes(row.encrypted_key)).decode("ascii"), fingerprint


def load_pilot_pair(secret: SecretStr) -> tuple[str, str]:
    try:
        with engine.begin() as connection:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            _scope(connection)
            certificate, key, _ = _read(connection, _cipher(secret))
        return certificate, key
    except Exception:
        # The rest of the POS remains available when QZ storage is unavailable.
        raise HTTPException(503, "The dedicated pilot QZ identity is unavailable") from None


def provision():
    from .qz_signing import QzSigningSettings, _parse_identity
    from scripts.create_qz_identity import generate_identity

    settings = QzSigningSettings()
    if (settings.qz_tray_certificate.get_secret_value() or settings.qz_tray_private_key.get_secret_value()
            or settings.qz_tray_certificate_file or settings.qz_tray_private_key_file
            or settings.qz_tray_trust_mode != "compatible"):
        raise ValueError("Conflicting signer settings")
    cipher = _cipher(settings.qz_pilot_wrap_key)
    with engine.begin() as connection:
        _scope(connection)
        connection.execute(text("SELECT pg_advisory_xact_lock(20615906524)"))
        exists = connection.scalar(text("SELECT to_regnamespace('escalar_qz') IS NOT NULL"))
        if not exists:
            connection.execute(text("CREATE SCHEMA escalar_qz"))
            connection.execute(text("REVOKE ALL ON SCHEMA escalar_qz FROM PUBLIC"))
            connection.execute(text(
                "CREATE TABLE escalar_qz.identity (singleton boolean PRIMARY KEY CHECK (singleton), "
                "sha256 char(64) NOT NULL, certificate text NOT NULL, encrypted_key bytea NOT NULL)"
            ))
            connection.execute(text("REVOKE ALL ON TABLE escalar_qz.identity FROM PUBLIC"))
            cert, key = generate_identity()
            ciphertext = cipher.encrypt(key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            ))
            connection.execute(text(
                "INSERT INTO escalar_qz.identity (singleton, sha256, certificate, encrypted_key) "
                "VALUES (true, :sha256, :certificate, :encrypted_key)"
            ), {"sha256": cert.fingerprint(hashes.SHA256()).hex(),
                "certificate": cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
                "encrypted_key": ciphertext})
        certificate, private_key, fingerprint = _read(connection, cipher)
        _parse_identity(certificate, private_key)
    return fingerprint


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["provision"])
    parser.parse_args()
    try:
        fingerprint = provision()
    except Exception:
        parser.exit(1, "Pilot QZ identity unavailable. Check the isolated service, database and wrapping secret.\n")
    print(f"Pilot QZ public SHA-256: {fingerprint}")
