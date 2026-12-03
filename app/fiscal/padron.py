"""Read the published SUNAT RUC directory. It contains no DNI or tax-regime lookup."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3


def index_path() -> Path:
    override = os.environ.get("FISCAL_PADRON_INDEX")
    if override:
        return Path(override)
    if os.environ.get("FISCAL_COMMERCIAL_ENABLED", "").lower() == "true":
        return Path(__file__).resolve().parents[2] / ".sunat" / "ruc.sqlite3"
    default_root = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "share"))
    return default_root / "EscalarAI" / "PadronSUNAT" / "ruc.sqlite3"


def lookup_ruc(number: str) -> dict:
    result = {"source": "sunat_padron", "name": None, "source_date": None, "status": "unavailable"}
    try:
        uri = index_path().resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as index:
            publication = index.execute("SELECT publication FROM source").fetchone()
            if not publication:
                return result
            rows = index.execute("SELECT DISTINCT name FROM taxpayer WHERE ruc = ? LIMIT 2", (number,)).fetchall()
    except (OSError, sqlite3.Error):
        return result
    result["source_date"] = publication[0]
    if len(rows) > 1:
        return {**result, "status": "ambiguous"}
    return {**result, "name": rows[0][0] if rows else None, "status": "found" if rows else "not_found"}
