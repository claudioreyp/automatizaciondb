"""Fiscal sandbox and separately scoped production pilot."""
from dataclasses import dataclass
import os
from pathlib import Path
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


PILOT_RUC = "20615906523"
PILOT_REGIME = "RMT"


@dataclass(frozen=True)
class FiscalSettings:
    enabled: bool = False
    root: Path = Path.home() / ".escalar-fiscal-local"
    key_file: Path = Path.home() / ".escalar-fiscal-local-key"
    development_network_allowed: bool = False
    max_attempts: int = 5
    lease_seconds: int = 90
    max_artifact_bytes: int = 20 * 1024 * 1024

    production_scope: tuple[int, int] | None = None
    production_issuance_enabled: bool = False
    commercial: bool = False

    @property
    def hosted(self):
        return self.commercial or self.production_scope is not None

    def allows_scope(self, business_id, branch_id):
        if self.commercial:
            return bool(self.enabled and business_id and branch_id)
        return self.enabled and self.production_scope == (business_id, branch_id)

    def matches_issuer(self, issuer):
        if self.commercial:
            return bool(issuer and self.allows_scope(issuer.business_id, issuer.branch_id)
                        and issuer.environment == "production" and issuer.verified_at
                        and issuer.tax_regime in {"NRUS", "RER", "RMT", "GENERAL"})
        return bool(issuer and self.allows_scope(issuer.business_id, issuer.branch_id)
                    and issuer.environment == "production" and issuer.ruc == PILOT_RUC
                    and issuer.tax_regime == PILOT_REGIME and issuer.verified_at)

    @classmethod
    def from_env(cls):
        environment = os.getenv("ENVIRONMENT", "development").lower()
        enabled = os.getenv("FISCAL_LOCAL_ENABLED", "false").lower() == "true"
        pilot = os.getenv("FISCAL_PILOT_ENABLED", "").lower() == "true"
        if os.getenv("FISCAL_COMMERCIAL_ENABLED", "").lower() == "true":
            if pilot or enabled or environment != "production":
                raise ValueError("FISCAL_COMMERCIAL_CONFIGURATION_CONFLICT")
            try:
                database = make_url(os.environ["DATABASE_URL"])
                if database.get_backend_name() not in {"postgres", "postgresql"}:
                    raise ValueError
            except (ArgumentError, KeyError, ValueError):
                raise ValueError("FISCAL_COMMERCIAL_REQUIRES_POSTGRES") from None
            return cls(enabled=True, commercial=True,
                       production_issuance_enabled=os.getenv("FISCAL_COMMERCIAL_ISSUANCE_ENABLED", "").lower() == "true")
        if pilot:
            if enabled or environment != "production":
                raise ValueError("FISCAL_PILOT_REQUIRES_PRODUCTION")
            try:
                database = make_url(os.environ["DATABASE_URL"])
                scope = (int(os.environ["FISCAL_PILOT_BUSINESS_ID"]), int(os.environ["FISCAL_PILOT_BRANCH_ID"]))
                if min(scope) < 1 or database.get_backend_name() not in {"postgresql", "postgres"}:
                    raise ValueError()
            except (ArgumentError, KeyError, ValueError):
                raise ValueError("FISCAL_PILOT_INVALID_CONFIGURATION") from None
            return cls(enabled=True, production_scope=scope, production_issuance_enabled=
                       os.getenv("FISCAL_PILOT_ISSUANCE_ENABLED", "").lower() == "true")
        if enabled and environment not in {"test", "development", "dev"}:
            raise ValueError("FISCAL_LOCAL_REQUIRES_LOCAL_ENVIRONMENT")
        if enabled:
            try:
                database = make_url(os.environ.get("DATABASE_URL", ""))
                sqlite_test = environment == "test" and database.drivername.startswith("sqlite")
                isolated_postgres_test = (environment == "test" and os.getenv("API_TOOLS_LOCAL_PG_TEST") == "true"
                    and database.database == "escalar_agent_isolated" and database.username == "api_tools_test")
                loopback_postgres = (database.drivername.startswith("postgresql")
                    and database.host in {"127.0.0.1", "localhost", "::1"}
                    and (str(database.database).startswith("escalar_fiscal_") or isolated_postgres_test))
                if not sqlite_test and not loopback_postgres:
                    raise ValueError()
            except Exception:
                raise ValueError("FISCAL_LOCAL_REQUIRES_ISOLATED_DATABASE") from None
        root = Path(os.getenv("FISCAL_LOCAL_ROOT", str(cls.root))).expanduser().resolve()
        key = Path(os.getenv("FISCAL_KEY_FILE", str(cls.key_file))).expanduser().resolve()
        if key == root or key.is_relative_to(root):
            raise ValueError("FISCAL_KEY_MUST_BE_OUTSIDE_DATA_DIRECTORY")
        return cls(enabled=enabled, root=root, key_file=key,
                   development_network_allowed=os.getenv("FISCAL_DEV_NETWORK_ALLOWED", "false").lower() == "true")

    def require_enabled(self):
        if not self.enabled:
            raise ValueError("FISCAL_LOCAL_DISABLED")


def retry_delay(attempt: int, *, random_value: float = 0.5) -> float:
    """Bounded exponential backoff with full jitter, no hidden request retries."""
    return max(0.0, min(1.0, random_value)) * min(300, 2 ** min(max(attempt, 1), 12))
