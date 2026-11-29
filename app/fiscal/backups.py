"""Encrypted, local-only PostgreSQL/artifact backups. Restoration pauses the worker."""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
from datetime import datetime, timezone
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.engine import make_url
from .config import FiscalSettings
from .security import CredentialVault, private_write_new

MAX_ARCHIVE_BYTES = 256 * 1024 * 1024


def _local_database(database_url):
    try:
        url = make_url(database_url)
        if not url.drivername.startswith("postgresql") or url.host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError()
        if not url.database or not url.username or not url.database.startswith("escalar_fiscal_"):
            raise ValueError()
        return url
    except Exception:
        raise ValueError("FISCAL_BACKUP_REQUIRES_ISOLATED_LOOPBACK_DATABASE") from None


def _postgres_args(program, database_url):
    url = _local_database(database_url)
    executable = shutil.which(program)
    if not executable:
        raise ValueError("FISCAL_POSTGRES_TOOLS_UNAVAILABLE")
    env = dict(os.environ)
    env["PGPASSWORD"] = url.password or ""
    # A password is never included in process arguments, diagnostics, or the archive.
    return [executable, "--host", url.host, "--port", str(url.port or 5432),
            "--username", url.username, "--dbname", url.database], env


def _run(command, env, *, data=None):
    try:
        result = subprocess.run(command, env=env, input=data, capture_output=True, timeout=60,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        raise ValueError("FISCAL_BACKUP_POSTGRES_OPERATION_FAILED") from None
    if result.returncode or len(result.stdout) > MAX_ARCHIVE_BYTES:
        raise ValueError("FISCAL_BACKUP_POSTGRES_OPERATION_FAILED")
    return result.stdout


def _archive(entries):
    manifest = {name: {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
                for name, data in entries.items()}
    entries = {**entries, "manifest.json": json.dumps({"version": 1, "files": manifest}, sort_keys=True).encode()}
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o600
            archive.addfile(info, io.BytesIO(data))
    if output.tell() > MAX_ARCHIVE_BYTES:
        raise ValueError("FISCAL_BACKUP_TOO_LARGE")
    return output.getvalue()


def create_backup(database_url, settings: FiscalSettings, destination):
    settings.require_enabled()
    CredentialVault(settings.root, settings.key_file).initialize()
    command, env = _postgres_args("pg_dump", database_url)
    dump = _run(command + ["--format=custom", "--no-owner", "--no-acl"], env)
    entries, total = {"database.dump": dump}, len(dump)
    for directory in ("artifacts", "credentials", "mail-spool"):
        base = settings.root / directory
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if path.is_symlink():
                raise ValueError("FISCAL_BACKUP_SYMLINK_NOT_ALLOWED")
            if path.is_file():
                data = path.read_bytes()
                total += len(data)
                if total > MAX_ARCHIVE_BYTES:
                    raise ValueError("FISCAL_BACKUP_TOO_LARGE")
                entries[path.relative_to(settings.root).as_posix()] = data
    entries["metadata.json"] = json.dumps({"version": 1, "created_at": datetime.now(timezone.utc).isoformat(),
        "restore_requires_reconciliation": True, "environment": "local-only"}).encode()
    encrypted = Fernet(settings.key_file.read_bytes().strip()).encrypt(_archive(entries))
    target = Path(destination).resolve()
    private_write_new(target, encrypted)
    return {"path": str(target), "sha256": hashlib.sha256(encrypted).hexdigest(),
            "encrypted": True, "restore_requires_reconciliation": True}


def _unpack(content):
    result, total = {}, 0
    try:
        with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as archive:
            for member in archive:
                path = Path(member.name)
                if (not member.isfile() or path.is_absolute() or ".." in path.parts or
                        member.name in result or member.size > MAX_ARCHIVE_BYTES):
                    raise ValueError()
                if member.name not in {"manifest.json", "metadata.json", "database.dump"} and not member.name.startswith(("artifacts/", "credentials/", "mail-spool/")):
                    raise ValueError()
                total += member.size
                if total > MAX_ARCHIVE_BYTES:
                    raise ValueError()
                result[member.name] = archive.extractfile(member).read()
        manifest = json.loads(result.pop("manifest.json"))
        if manifest["version"] != 1 or set(manifest["files"]) != set(result):
            raise ValueError()
        for name, data in result.items():
            if manifest["files"][name] != {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}:
                raise ValueError()
        if "database.dump" not in result:
            raise ValueError()
        return result
    except (OSError, KeyError, ValueError, tarfile.TarError, json.JSONDecodeError):
        raise ValueError("FISCAL_BACKUP_INVALID_ARCHIVE") from None


def restore_backup(source, database_url, settings: FiscalSettings, restored_root):
    """Only an empty synthetic DB and a new directory are allowed; never overwrite."""
    settings.require_enabled()
    target = Path(restored_root).resolve()
    if target.exists() or target == settings.root.resolve() or target.is_relative_to(settings.root.resolve()):
        raise ValueError("FISCAL_RESTORE_REQUIRES_NEW_DIRECTORY")
    _local_database(database_url)
    try:
        encrypted = Path(source).read_bytes()
        if len(encrypted) > MAX_ARCHIVE_BYTES * 2:
            raise ValueError()
        content = Fernet(settings.key_file.read_bytes().strip()).decrypt(encrypted)
    except (OSError, InvalidToken, ValueError):
        raise ValueError("FISCAL_BACKUP_DECRYPTION_FAILED") from None
    entries = _unpack(content)
    # Check emptiness before pg_restore; no destructive --clean is used.
    command, env = _postgres_args("psql", database_url)
    count = _run(command + ["--no-psqlrc", "--tuples-only", "--no-align", "--command",
        "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'"], env).strip()
    if count != b"0":
        raise ValueError("FISCAL_RESTORE_REQUIRES_EMPTY_DATABASE")
    command, env = _postgres_args("pg_restore", database_url)
    _run(command + ["--no-owner", "--no-acl", "--single-transaction", "--exit-on-error"], env,
         data=entries.pop("database.dump"))
    target.mkdir(parents=True, exist_ok=False)
    private_write_new(target / "RESTORE_RECONCILIATION_REQUIRED",
        b"Worker paused. Reconcile numbering and uncertain documents before explicitly removing this marker.\n")
    for name, data in entries.items():
        if name == "metadata.json" or name.startswith(("artifacts/", "credentials/", "mail-spool/")):
            private_write_new(target / name, data)
        else:
            raise ValueError("FISCAL_BACKUP_INVALID_ARCHIVE")
    return {"restored_root": str(target), "worker_paused": True, "reconciliation_required": True}


def backup_if_due(database_url, settings, *, interval_seconds=86400):
    """Local launcher hook. File timestamps are schedule state, never send authorization."""
    directory = settings.root / "backups"
    directory.mkdir(parents=True, exist_ok=True)
    backups = sorted(directory.glob("fiscal-*.enc"), key=lambda value: value.stat().st_mtime)
    now = datetime.now(timezone.utc)
    if backups and now.timestamp() - backups[-1].stat().st_mtime < interval_seconds:
        return None
    return create_backup(database_url, settings, directory / f"fiscal-{now.strftime('%Y%m%dT%H%M%S')}.enc")
