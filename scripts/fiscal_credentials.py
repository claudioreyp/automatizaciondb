"""Local administrator command. Credentials never travel through the POS."""
import argparse
from getpass import GetPassWarning, getpass
import json
import sys
import warnings
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.fiscal.config import FiscalSettings
from app.fiscal.security import CredentialVault, ProviderCredentials
from app.fiscal.transport import ApiSunatClient, ProviderError


class SecretSafeArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Argumentos inválidos. Usa --help; no incluyas credenciales en los argumentos.\n")


def main():
    parser = SecretSafeArgumentParser(description="Configura únicamente credenciales APISUNAT de desarrollo.")
    parser.add_argument("operation", choices=("set", "status", "check"))
    parser.add_argument("--business-id", required=True, type=int)
    parser.add_argument("--branch-id", required=True, type=int)
    parser.add_argument("--document-type", default="03", choices=("01", "03", "07", "08"))
    parser.add_argument("--series", default="B001")
    args = parser.parse_args()
    try:
        settings = FiscalSettings.from_env()
        settings.require_enabled()
        vault = CredentialVault(settings.root, settings.key_file)
        if args.operation == "set":
            if not sys.stdin.isatty():
                raise ValueError("INTERACTIVE_SECRET_INPUT_REQUIRED")
            try:
                persona_id = input("personaId de DESARROLLO: ").strip()
                with warnings.catch_warnings():
                    warnings.simplefilter("error", GetPassWarning)
                    token = getpass("personaToken de DESARROLLO (oculto): ").strip()
            except (GetPassWarning, EOFError):
                raise ValueError("INTERACTIVE_SECRET_INPUT_REQUIRED") from None
            if token.startswith("PRD_"):
                raise ValueError("FISCAL_PRODUCTION_DISABLED")
            vault.save(args.business_id, args.branch_id, ProviderCredentials(persona_id, token))
            print(json.dumps({"configured": True, "environment": "development"}))
        elif args.operation == "status":
            print(json.dumps(vault.metadata(args.business_id, args.branch_id)))
        else:
            credential = vault.load(args.business_id, args.branch_id)
            result = ApiSunatClient(credential, settings=settings).check_connection(args.document_type, args.series)
            print(json.dumps({key: result[key] for key in ("production", "type", "serie", "lastNumber", "suggestedNumber", "numbering_state")}))
    except (ValueError, ProviderError) as error:
        print(json.dumps({"error": str(error)}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
