"""Branch-owned presentation for customer documents, frozen before printing."""

import base64
import binascii
import io
import os
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import Branch, BranchSettings
from .printing_settings import BRANCH_RASTER
from .fiscal.config import FiscalSettings


PNG_PREFIX = "data:image/png;base64,"
MAX_LOGO_URL = 18000
TEXT_FIELDS = {"footer": 500, "boleta_footer": 500, "factura_footer": 500,
               "boleta_subtitle": 80, "factura_subtitle": 80}


def rasterize_logo(raw: bytes, *, normalized_input: bool = False) -> str:
    """Remove metadata/transparency and bound the bitmap before it reaches QZ or PDF."""
    try:
        with Image.open(io.BytesIO(raw)) as source:
            if source.format not in {"PNG", "JPEG", "WEBP"} or source.width * source.height > 16_000_000:
                raise ValueError("La imagen supera el tamaño admitido.")
            if normalized_input and (source.format != "PNG" or source.width > 320 or source.height > 160):
                raise ValueError("El logo térmico debe ser un PNG de hasta 320 por 160 píxeles.")
            source.thumbnail((320, 160), Image.Resampling.LANCZOS)
            rgba = ImageOps.exif_transpose(source).convert("RGBA")
            rgba.thumbnail((320, 160), Image.Resampling.LANCZOS)
            paper = Image.new("RGB", rgba.size, "white")
            paper.paste(rgba, mask=rgba.getchannel("A"))
            out = io.BytesIO()
            paper.convert("1").save(out, format="PNG")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("El logo debe ser una imagen PNG, JPEG o WebP válida.") from exc
    return PNG_PREFIX + base64.b64encode(out.getvalue()).decode("ascii")


@lru_cache(maxsize=32)
def normalized_logo(url: str) -> str:
    if len(url) > MAX_LOGO_URL or not url.startswith(PNG_PREFIX):
        raise ValueError("El logo térmico no es válido.")
    try:
        raw = base64.b64decode(url[len(PNG_PREFIX):], validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("El logo térmico no es válido.") from exc
    return rasterize_logo(raw, normalized_input=True)


def validate_branding(value: dict) -> None:
    if not isinstance(value, dict) or value.keys() - (TEXT_FIELDS.keys() | {"logo_source", "custom_logo"}):
        raise ValueError("Formato de comprobante desconocido.")
    source = value.get("logo_source", "branch")
    if source not in ("branch", "custom", "none"):
        raise ValueError("Elige el origen del logo.")
    for key, limit in TEXT_FIELDS.items():
        text = value.get(key, "")
        if not isinstance(text, str) or len(text) > limit or any(
            (ord(char) < 32 and char not in "\r\n\t") or ord(char) == 127 for char in text
        ):
            raise ValueError(f"Texto inválido en {key} (máximo {limit} caracteres).")
    logo = value.get("custom_logo")
    if logo is not None:
        if not isinstance(logo, str):
            raise ValueError("El logo térmico no es válido.")
        normalized_logo(logo)
    elif source == "custom":
        raise ValueError("Sube una imagen para usar un logo propio.")


@lru_cache(maxsize=48)
def _local_branch_raster(path: str, upload_root: Path) -> str | None:
    # Branch media uploads have unique immutable storage paths.
    try:
        target = Path(path).resolve()
        if upload_root not in target.parents or not target.is_file() or target.stat().st_size > 8 * 1024 * 1024:
            return None
        return rasterize_logo(target.read_bytes())
    except (OSError, ValueError):
        return None


def branch_logo(branch: Branch, template: dict) -> str | None:
    path = branch.logo_storage_path
    if not path:
        return None
    asset = template.get(BRANCH_RASTER)
    if isinstance(asset, dict) and asset.get("path") == path:
        try:
            url = asset.get("png")
            return normalized_logo(url) if isinstance(url, str) else None
        except ValueError:
            return None
    if path.startswith("supabase://"):
        return None
    return _local_branch_raster(path, get_settings().upload_dir.resolve())


def presentation(branch: Branch, template: dict, kind: str) -> dict:
    brand = template.get("branding") or {}
    try:
        validate_branding(brand)
    except ValueError:
        # Older generic templates could contain unrecognized extension values.
        brand = {}
    source = brand.get("logo_source", "branch")
    logo = None
    if source == "branch":
        logo = branch_logo(branch, template)
    elif source == "custom" and brand.get("custom_logo"):
        logo = normalized_logo(brand["custom_logo"])
    if kind == "nota":
        specific = template.get("footer_text") if template.get("footer_enabled") else ""
    else:
        specific = brand.get(f"{kind}_footer")
    specific = specific.strip() if isinstance(specific, str) else ""
    return {"logo_data_url": logo, "footer": specific or (brand.get("footer") or "").strip(),
            "subtitle": (brand.get(f"{kind}_subtitle") or "").strip()}


def branding_enabled(business_id: int, branch_id: int) -> bool:
    modes = ("FISCAL_LOCAL_ENABLED", "FISCAL_PILOT_ENABLED", "FISCAL_COMMERCIAL_ENABLED")
    if not any(os.getenv(flag, "").lower() == "true" for flag in modes):
        return False
    try:
        settings = FiscalSettings.from_env()
    except ValueError:
        return False
    return settings.enabled and (not settings.hosted or settings.allows_scope(business_id, branch_id))


def freeze_customer_template(branch: Branch, template: dict) -> dict:
    if not branch or not branding_enabled(branch.business_id, branch.id):
        return template
    resolved = presentation(branch, template, "nota")
    result = {k: v for k, v in template.items() if k not in {"branding", BRANCH_RASTER, "logo_data_url"}}
    if resolved["logo_data_url"]:
        result["logo_data_url"] = resolved["logo_data_url"]
    if resolved["footer"] and template.get("branding"):
        result.update(footer_enabled=True, footer_text=resolved["footer"])
    return result


def receipt_presentation(db: Session, business_id: int, branch_id: int, document_type: str) -> dict:
    branch = db.scalar(select(Branch).where(Branch.id == branch_id, Branch.business_id == business_id))
    if branch is None:
        raise ValueError("La sucursal no corresponde al emisor.")
    template = db.scalar(select(BranchSettings.customer_ticket_template).where(
        BranchSettings.branch_id == branch_id, BranchSettings.business_id == business_id,
    )) or {}
    kind = {"01": "factura", "03": "boleta"}.get(document_type)
    if kind is None:
        raise ValueError("Tipo de comprobante no admitido para impresión.")
    return presentation(branch, template, kind)
