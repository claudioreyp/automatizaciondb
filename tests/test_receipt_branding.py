import base64
import io
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from sqlalchemy import func, select

from app.config import get_settings
from app import settings_api
from app.settings_service import serialize_branch_settings
from app.database import SessionLocal
from app.models import Branch, BranchSettings, PrintJob
from app.receipt_branding import (
    PNG_PREFIX, freeze_customer_template, normalized_logo, presentation, rasterize_logo,
    receipt_presentation, validate_branding,
)
from test_command_workflow import create_order, send_order
from test_pos_printing import enable, jobs
from test_printing_checkout_settings import profile_url, save_profile


@pytest.fixture(autouse=True)
def local_branding(monkeypatch):
    monkeypatch.setenv("FISCAL_LOCAL_ENABLED", "true")


@pytest.fixture
def commercial_branding(local_branding, monkeypatch):
    # FiscalSettings validates this URL. SessionLocal remains bound to the isolated test database.
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("DATABASE_URL", "postgresql://synthetic@127.0.0.1:1/offline")
    monkeypatch.setenv("FISCAL_LOCAL_ENABLED", "false")
    monkeypatch.setenv("FISCAL_PILOT_ENABLED", "false")
    monkeypatch.setenv("FISCAL_COMMERCIAL_ENABLED", "true")


def image_bytes(size=(40, 24)):
    buffer = io.BytesIO()
    Image.new("RGBA", size, (0, 0, 0, 120)).save(buffer, format="PNG")
    return buffer.getvalue()


def test_branch_logo_and_footer_are_branch_owned_and_frozen(tenant, monkeypatch, tmp_path):
    path = tmp_path / "original.png"
    path.write_bytes(image_bytes((640, 320)))
    monkeypatch.setattr(get_settings(), "upload_dir", tmp_path)
    enable(tenant)
    with SessionLocal.begin() as db:
        branch = db.get(Branch, tenant["branch_id"])
        branch.logo_storage_path = str(path)
        profile = db.scalar(select(BranchSettings).where(BranchSettings.branch_id == branch.id))
        template = {"branding": {"footer": "Vuelve pronto", "boleta_footer": "Gracias",
                                 "factura_subtitle": "Copia del cliente"}}
        profile.customer_ticket_template = template
        db.flush()
        note = freeze_customer_template(branch, template)
        boleta = receipt_presentation(db, branch.business_id, branch.id, "03")
        factura = receipt_presentation(db, branch.business_id, branch.id, "01")
        assert template["branding"]["footer"] == note["footer_text"] == factura["footer"]
        assert boleta["footer"] == "Gracias" and factura["subtitle"] == "Copia del cliente"
        assert note["logo_data_url"] == boleta["logo_data_url"] == factura["logo_data_url"]
        assert "branding" not in note
        png = base64.b64decode(note["logo_data_url"].removeprefix(PNG_PREFIX))
        with Image.open(io.BytesIO(png)) as logo:
            assert logo.mode == "1" and logo.size == (320, 160)
        branch.logo_storage_path = None
        assert not presentation(branch, template, "nota")["logo_data_url"]
        assert boleta["logo_data_url"]
        with pytest.raises(ValueError):
            receipt_presentation(db, tenant["other_business_id"], branch.id, "01")


def test_commercial_custom_logo_and_footers_are_saved_and_frozen(commercial_branding, client, auth_headers, tenant):
    enable(tenant)
    config = client.get(profile_url(tenant), headers=auth_headers).json()["printer_config"]
    raw_logo = PNG_PREFIX + base64.b64encode(image_bytes()).decode("ascii")
    brand = {"logo_source": "custom", "custom_logo": raw_logo, "footer": "Al pie",
             "factura_footer": "Gracias por su visita"}
    template = {"branding": brand}
    profile = save_profile(client, tenant, auth_headers, printer_config=config, customer_ticket_template=template)
    assert profile.status_code == 200, profile.text
    assert client.get(profile_url(tenant), headers=auth_headers).json() == profile.json()
    with SessionLocal() as db:
        boleta = receipt_presentation(db, tenant["business_id"], tenant["branch_id"], "03")
        factura = receipt_presentation(db, tenant["business_id"], tenant["branch_id"], "01")
        assert boleta["footer"] == brand["footer"] and factura["footer"] == brand["factura_footer"]
        assert boleta["logo_data_url"] == factura["logo_data_url"] == normalized_logo(raw_logo)
        assert not receipt_presentation(db, tenant["other_business_id"], tenant["other_branch_id"], "01")["logo_data_url"]
    body = {"advanced_printing": True, "expected_version": profile.json()["version"], "customer_ticket_template": template}
    cashier = {**auth_headers, "X-Dev-Role": "cashier", "Idempotency-Key": "cashier-brand"}
    assert client.patch(profile_url(tenant), headers=cashier, json=body).status_code == 403
    other_branch = profile_url({"branch_id": tenant["other_branch_id"]})
    assert client.patch(other_branch, headers={**auth_headers, "Idempotency-Key": "foreign-brand"}, json=body).status_code == 403
    old_client = save_profile(client, tenant, auth_headers, printer_config=config, customer_ticket_template={"header_enabled": False})
    assert old_client.json()["customer_ticket_template"]["branding"] == brand
    order = create_order(client, tenant, auth_headers)
    send_order(client, order, auth_headers)
    documents = jobs(client, order, auth_headers)["items"]
    note = next(job for job in documents if job["job_type"] == "customer_receipt")["payload"]["template"]
    kitchen = next(job for job in documents if job["job_type"] == "kitchen_ticket")["payload"]["template"]
    assert note["logo_data_url"] == normalized_logo(raw_logo)
    assert note["footer_text"] == "Al pie"
    assert "branding" not in note and "logo_data_url" not in kitchen
    frozen = deepcopy(documents)
    save_profile(client, tenant, auth_headers, printer_config=config, customer_ticket_template={"branding": {"logo_source": "none", "footer": ""}})
    assert frozen == jobs(client, order, auth_headers)["items"]


def test_pilot_branding_stays_scoped(commercial_branding, client, auth_headers, tenant, monkeypatch):
    monkeypatch.setenv("FISCAL_COMMERCIAL_ENABLED", "false")
    monkeypatch.setenv("FISCAL_PILOT_ENABLED", "true")
    monkeypatch.setenv("FISCAL_PILOT_BUSINESS_ID", str(tenant["other_business_id"]))
    monkeypatch.setenv("FISCAL_PILOT_BRANCH_ID", str(tenant["other_branch_id"]))
    before = client.get(profile_url(tenant), headers=auth_headers).json()
    response = save_profile(client, tenant, auth_headers, customer_ticket_template={"branding": {"footer": "Solo piloto"}})
    assert response.status_code == 403
    assert client.get(profile_url(tenant), headers=auth_headers).json() == before


def test_blank_specific_footer_and_compact_own_raster():
    branch = Branch(logo_storage_path=None)
    url = rasterize_logo(image_bytes())
    data = {"footer": "General", "boleta_footer": "  ", "logo_source": "custom", "custom_logo": url}
    validate_branding(data)
    assert presentation(branch, {"branding": data}, "boleta") == {
        "footer": "General", "subtitle": "", "logo_data_url": normalized_logo(url),
    }
    assert freeze_customer_template(branch, {"footer_text": "Especial", "footer_enabled": True, "branding": data})["footer_text"] == "Especial"
    for invalid in [{"logo_source": "custom"}, {"custom_logo": "https://example.invalid/logo.svg"},
                    {"boleta_footer": "A" * 501}, {"footer": "\u0000"}, {"custom_logo": PNG_PREFIX + "A" * 20000}]:
        with pytest.raises(ValueError):
            validate_branding(invalid)


@pytest.mark.parametrize("commercial", [False, True], ids=["fiscal-disabled", "commercial"])
def test_note_preview_is_available_without_pilot_or_printer(client, auth_headers, tenant, monkeypatch, commercial):
    monkeypatch.setenv("FISCAL_LOCAL_ENABLED", "false")
    monkeypatch.setenv("FISCAL_PILOT_ENABLED", "false")
    monkeypatch.setenv("FISCAL_COMMERCIAL_ENABLED", str(commercial).lower())
    order = create_order(client, tenant, auth_headers, dine_in=True)
    path = f"/api/v1/orders/{order['id']}/printing/customer-template"
    cashier = {**auth_headers, "X-Dev-Role": "cashier"}
    with SessionLocal.begin() as db:
        sibling = Branch(business_id=tenant["business_id"], slug="second", name="Second")
        db.add(sibling)
        db.flush()
        sibling_id = sibling.id

    assert client.get(profile_url(tenant), headers=cashier).status_code == 403
    response = client.get(path, headers=cashier)
    assert response.status_code == 200, response.text
    assert response.json()["paper_width_mm"] == 80
    assert response.json()["template"]["font_size"] == "normal"
    assert client.get(path, headers={**cashier, "X-Branch-Id": str(sibling_id)}).status_code == 404
    other = {**cashier, "X-Business-Id": str(tenant["other_business_id"]),
             "X-Branch-Id": str(tenant["other_branch_id"])}
    assert client.get(path, headers=other).status_code == 404
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(PrintJob)) == 0


def test_cashier_can_read_note_without_management_access_or_queue_writes(client, auth_headers, tenant):
    enable(tenant, paper_width_mm=58)
    profile = client.get(profile_url(tenant), headers=auth_headers).json()
    save_profile(client, tenant, auth_headers, printer_config=profile["printer_config"],
                 customer_ticket_template={"branding": {"footer": "Primera versión"}})
    order = create_order(client, tenant, auth_headers)
    path = f"/api/v1/orders/{order['id']}/printing/customer-template"
    cashier = {**auth_headers, "X-Dev-Role": "cashier"}
    assert client.get(profile_url(tenant), headers=cashier).status_code == 403
    response = client.get(path, headers=cashier)
    assert response.status_code == 200, response.text
    assert response.json()["paper_width_mm"] == 58
    assert response.json()["template"]["footer_text"] == "Primera versión"
    assert client.get(path, headers={**auth_headers, "X-Dev-Role": "kitchen"}).status_code in (403, 404)
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(PrintJob)) == 0
    send_order(client, order, auth_headers)
    save_profile(client, tenant, auth_headers, printer_config={**profile["printer_config"], "paper_width_mm": 80},
                 customer_ticket_template={"branding": {"footer": "Segunda versión"}})
    assert client.get(path, headers=cashier).json() == response.json()


def test_legacy_remote_preview_and_explicit_logo_save_are_separate(client, auth_headers, tenant, monkeypatch):
    enable(tenant)
    remote = "supabase://impulsa-private/business-media/fixture.png"
    with SessionLocal.begin() as db:
        branch = db.get(Branch, tenant["branch_id"])
        branch.logo_storage_path = remote
        version = branch.version
    reader = AsyncMock(return_value=(image_bytes(), "image/png"))
    monkeypatch.setattr(settings_api, "load_private_file", reader)
    path = profile_url(tenant)
    available = client.get(path, headers=auth_headers).json()
    reader.assert_awaited_once_with(remote)
    assert available["branch_logo_status"] == "available" and available["branch_logo_version"] == version
    with SessionLocal() as db:
        assert not receipt_presentation(db, tenant["business_id"], tenant["branch_id"], "03")["logo_data_url"]
    payload = {"advanced_printing": True, "expected_version": available["version"],
               "prepare_branch_logo_version": version, "printer_config": available["printer_config"]}
    headers = {**auth_headers, "Idempotency-Key": "prepare-remote-branch-logo"}
    assert client.patch(path, json={**payload, "prepare_branch_logo_version": version + 1}, headers=headers).status_code == 409
    saved = client.patch(path, json=payload, headers=headers)
    assert saved.status_code == 200, saved.text
    ready = saved.json()
    assert ready["branch_logo_status"] == "ready"
    assert ready["branch_print_logo"] == available["branch_print_logo"]
    assert remote not in saved.text
    calls = reader.await_count
    assert client.patch(path, json=payload, headers=headers).json() == ready
    assert client.get(path, headers=auth_headers).json() == ready
    with SessionLocal() as db:
        assert receipt_presentation(db, tenant["business_id"], tenant["branch_id"], "01")["logo_data_url"] == ready["branch_print_logo"]
        stored = db.scalar(select(BranchSettings).where(BranchSettings.branch_id == tenant["branch_id"]))
        assert remote not in str(serialize_branch_settings(stored))
    assert reader.await_count == calls
