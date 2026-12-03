"""Offline thermal copies, one-time cashier/branding snapshot and original-file fallback."""
from dataclasses import replace
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from shutil import which
from subprocess import run
from threading import Event
from types import SimpleNamespace
from zipfile import ZipFile
from xml.etree import ElementTree

from PIL import Image
from pypdf import PdfReader
import pytest
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas
from sqlalchemy import select
import zxingcpp

from app.database import SessionLocal
from app.errors import CodedHTTPException
from app.fiscal.artifacts import ArtifactStore
from app.fiscal import worker
from app.fiscal.models import FiscalArtifact, FiscalAttempt, FiscalDocument, FiscalEvent, FiscalIssuer, FiscalJob
from app.fiscal.transport import ProviderError
from app.fiscal.service import create_document, serialize_document, save_settings
from app.fiscal.thermal_pdf import render_receipt
from app.fiscal.thermal_receipts import (sample_receipt, ThermalPreviewInput, thermal_pdf_response,
                                         thermal_preview_response)
from app.fiscal.thermal_source import signed_receipt
from app.models import BranchSettings, Order, OrderItem, Payment, StaffMember
from app.receipt_branding import rasterize_logo
from test_fiscal_core import actor, configured, fiscal_client, sale, reserve, settings_body  # existing isolated fixtures


SAMPLE_CODE = "20100070970|01|F001|00000004|4.58|30.00|2026-11-28 13:30:48|6|20100070970|TW9ja0RpZ2VzdA=="
SUNAT_CODE = SAMPLE_CODE.replace(" 13:30:48", "")


def test_receipt_printer_uses_current_branch_settings_even_for_an_existing_document(fiscal_client, actor, sale):
    with SessionLocal.begin() as db:
        row, _ = reserve(db, actor, sale)
        endpoint = f"/api/v1/fiscal/documents/{row.id}/receipt-printer"
    baseline = fiscal_client.get(endpoint)
    assert baseline.status_code == 200
    assert baseline.json() == {"branch_id": actor.branch_id, "printer_name": None,
                               "paper_width_mm": 80, "copies": 1, "print_language": "pixel"}
    with SessionLocal.begin() as db:
        settings = db.scalar(select(BranchSettings).where(BranchSettings.branch_id == actor.branch_id))
        if settings is None:
            settings = BranchSettings(business_id=actor.business_id, branch_id=actor.branch_id)
            db.add(settings)
        settings.advanced_printing = True
        settings.printer_config = {"printer_name": "Caja", "paper_width_mm": 58, "copies": 2, "print_language": "escpos"}
    response = fiscal_client.get(endpoint)
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json() == {"branch_id": actor.branch_id, "printer_name": "Caja",
                               "paper_width_mm": 58, "copies": 2, "print_language": "escpos"}
    assert fiscal_client.get("/api/v1/fiscal/documents/missing/receipt-printer").status_code == 404


def embedded_pdf(qr):
    image = zxingcpp.write_barcode_to_image(zxingcpp.create_barcode(qr, zxingcpp.QRCode), 5)
    bitmap = Image.frombytes("L", (image.shape[1], image.shape[0]), bytes(image))
    buf = BytesIO()
    canvas = Canvas(buf)
    canvas.drawImage(ImageReader(bitmap), 20, 20, 130, 130)
    canvas.save()
    return buf.getvalue()


def archived_xml():
    raw = '''<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
       xmlns:ds="http://www.w3.org/2000/09/xmldsig#">
       <ds:Signature><ds:SignedInfo><ds:Reference URI=""><ds:DigestValue>TW9ja0RpZ2VzdA==</ds:DigestValue></ds:Reference></ds:SignedInfo></ds:Signature>
       <ID>F001-00000004</ID><IssueDate>2026-11-28</IssueDate><IssueTime>13:30:48</IssueTime><InvoiceTypeCode>01</InvoiceTypeCode>
       <DocumentCurrencyCode>PEN</DocumentCurrencyCode><AccountingSupplierParty><Party><PartyIdentification><ID>20100070970</ID></PartyIdentification>
       <PartyLegalEntity><RegistrationName>Restaurante de muestra</RegistrationName><RegistrationAddress><AddressLine><Line>Av. Perú 123</Line></AddressLine></RegistrationAddress></PartyLegalEntity>
       </Party></AccountingSupplierParty><AccountingCustomerParty><Party><PartyIdentification><ID schemeID="6">20100070970</ID></PartyIdentification>
       <PartyLegalEntity><RegistrationName>Cliente de muestra SAC</RegistrationName></PartyLegalEntity></Party></AccountingCustomerParty>
       <TaxTotal><TaxAmount>4.58</TaxAmount></TaxTotal><LegalMonetaryTotal><LineExtensionAmount>25.42</LineExtensionAmount><PayableAmount>30.00</PayableAmount></LegalMonetaryTotal>
       <InvoiceLine><InvoicedQuantity>1</InvoicedQuantity><LineExtensionAmount>25.42</LineExtensionAmount><TaxTotal><TaxAmount>4.58</TaxAmount><TaxSubtotal><TaxableAmount>25.42</TaxableAmount><TaxAmount>4.58</TaxAmount><TaxCategory><Percent>18</Percent><TaxExemptionReasonCode>10</TaxExemptionReasonCode><TaxScheme><ID>1000</ID></TaxScheme></TaxCategory></TaxSubtotal></TaxTotal>
       <PricingReference><AlternativeConditionPrice><PriceAmount>30</PriceAmount></AlternativeConditionPrice></PricingReference>
       <Item><Description>Pizza de demostración</Description></Item></InvoiceLine></Invoice>'''
    buf = BytesIO()
    with ZipFile(buf, "w") as archive:
        archive.writestr("factura.xml", raw)
    return buf.getvalue()


def mock_row():
    return SimpleNamespace(ruc="20100070970", document_type="01", number=4, series="F001", snapshot={
        "issuer": {"tax_regime": "RMT"}, "customer": {"document_type": "RUC", "document_number": "20100070970"},
        "total": "30.00", "tax_amount": "4.58"})


@pytest.mark.parametrize("provider_code", [SAMPLE_CODE, SUNAT_CODE])
def test_provider_xml_and_original_qr_must_agree(provider_code):
    data = signed_receipt(mock_row(), archived_xml(), embedded_pdf(provider_code))
    assert data["qr"] == SUNAT_CODE and data["total"] == "30.00"
    assert data["customer_doc"] == "RUC 20100070970" and data["tax_summary"][-1] == ("IGV (18%)", Decimal("4.58"))
    with pytest.raises(ValueError):
        signed_receipt(mock_row(), archived_xml(), embedded_pdf(SAMPLE_CODE.replace("4.58|30", "0.00|30")))
    foreign = mock_row()
    foreign.ruc = "20999999999"
    with pytest.raises(ValueError):
        signed_receipt(foreign, archived_xml(), embedded_pdf(SAMPLE_CODE))


def test_issue_date_and_digest_must_match_without_inventing_missing_values():
    with ZipFile(BytesIO(archived_xml())) as archive:
        xml = archive.read("factura.xml")
    row = mock_row()
    pdf = embedded_pdf(SUNAT_CODE)
    without_time = xml.replace(b"<IssueTime>13:30:48</IssueTime>", b"")
    assert signed_receipt(row, without_time, pdf)["datetime"] == "28/11/2026"
    with pytest.raises(ValueError):
        signed_receipt(row, xml.replace(b"<IssueDate>2026-11-28</IssueDate>", b""), pdf)
    with pytest.raises(ValueError):
        signed_receipt(row, xml.replace(b"TW9ja0RpZ2VzdA==", b"T3RybyBoYXNo"), pdf)
    row.snapshot["issued_at"] = "2026-11-29"
    with pytest.raises(ValueError):
        signed_receipt(row, xml, pdf)


def test_mixed_affectations_and_discounts_reconcile_to_signed_total():
    with ZipFile(BytesIO(archived_xml())) as source:
        xml = ElementTree.fromstring(source.read("factura.xml"))
    # Repeat a synthetic line as an exonerated and an unaffected concept.
    for scheme, reason in (("9997", "20"), ("9998", "30")):
        item = deepcopy(xml.find("{*}InvoiceLine"))
        for leaf, value in (("LineExtensionAmount", "5.00"), ("TaxAmount", "0.00"), ("TaxableAmount", "5.00"),
                            ("Percent", "0"), ("TaxExemptionReasonCode", reason), ("PriceAmount", "5.00")):
            for node in item.findall(".//{*}" + leaf):
                node.text = value
        item.find(".//{*}TaxScheme/{*}ID").text = scheme
        xml.append(item)
    xml.find("{*}LegalMonetaryTotal/{*}LineExtensionAmount").text = "35.42"
    xml.find("{*}LegalMonetaryTotal/{*}PayableAmount").text = "40.00"
    row = mock_row()
    row.snapshot.update(total="40", subtotal="43", discount="3", delivery_fee="0")
    pdf = embedded_pdf(SAMPLE_CODE.replace("|30.00|", "|40.00|"))
    receipt = signed_receipt(row, ElementTree.tostring(xml), pdf)
    assert dict(receipt["tax_summary"]) == {"Op. gravada": Decimal("25.42"), "IGV (18%)": Decimal("4.58"),
                                             "Op. exonerada": Decimal("5"), "Op. inafecta": Decimal("5")}
    assert receipt["discount_included"] == 3 and receipt["total"] == "40.00"
    row.snapshot["discount"] = "5"
    with pytest.raises(ValueError, match="Descuento"):
        signed_receipt(row, ElementTree.tostring(xml), pdf)
    row.snapshot["discount"] = "3"
    xml.find("{*}InvoiceLine/{*}TaxTotal/{*}TaxSubtotal/{*}TaxCategory/{*}Percent").text = "0"
    with pytest.raises(ValueError, match="Afectación"):
        signed_receipt(row, ElementTree.tostring(xml), pdf)


@pytest.mark.parametrize("width,doc_type,nrus", [(58, "03", True), (80, "01", False)])
def test_pdf_size_seller_footer_logo_tax_and_printed_qr(tmp_path, width, doc_type, nrus):
    data = sample_receipt(doc_type, nrus=nrus)
    # The strict renderer is shared. Official payload here is a synthetic, long QR.
    data["qr"] = SAMPLE_CODE
    buf = BytesIO()
    Image.new("RGB", (48, 24), "black").save(buf, format="PNG")
    presentation = {"logo_data_url": rasterize_logo(buf.getvalue()), "footer": "Gracias por volver",
                    "subtitle": "Salón", "seller": "Jorge Pérez", "payment_methods": ["Efectivo"]}
    content = render_receipt(data, presentation, width, environment="sample")
    page = PdfReader(BytesIO(content)).pages[0]
    assert float(page.mediabox.width)*25.4/72 == pytest.approx(width, abs=.01)
    text = page.extract_text()
    assert all(value in text for value in ("Jorge Pérez", "Gracias por volver", "Salón", "30.00", "SIN VALOR", "Contado"))
    assert ("IGV" in text) == (not nrus)
    assert "apisunat.com/buscar" not in text
    assert len(page.images) == 1
    if which("pdftoppm"):
        source = tmp_path/"receipt.pdf"
        source.write_bytes(content)
        run(["pdftoppm", "-r", "203", "-png", "-singlefile", str(source), str(tmp_path/"paper")], check=True)
        with Image.open(tmp_path/"paper.png") as bitmap:
            assert [code.text for code in zxingcpp.read_barcodes(bitmap)] == [SAMPLE_CODE]


@pytest.mark.parametrize("width", [58, 80])
@pytest.mark.parametrize("doc_type", ["01", "03"])
def test_production_footer_and_readable_qr_match_signed_document(tmp_path, width, doc_type):
    row = mock_row()
    street = "Av. Perú 123, interior 7, urbanización San José, Piura"
    with ZipFile(BytesIO(archived_xml())) as archive:
        xml = archive.read("factura.xml").replace("Av. Perú 123".encode(), street.encode())
    provider_code = SAMPLE_CODE
    if doc_type == "03":
        row.document_type, row.series = "03", "B001"
        xml = xml.replace(b"F001-", b"B001-").replace(b">01</InvoiceTypeCode>", b">03</InvoiceTypeCode>")
        provider_code = provider_code.replace("|01|F001|", "|03|B001|")
    source = signed_receipt(row, xml, embedded_pdf(provider_code))
    presentation = {"seller": "Jorge Pérez", "footer": "¡Gracias por tu visita!", "payment_methods": ["Efectivo"]}
    content = render_receipt(source, presentation, width, environment="production")
    page = PdfReader(BytesIO(content)).pages[0]
    printable = " ".join(page.extract_text().split())
    assert float(page.mediabox.width) * 25.4 / 72 == pytest.approx(width, abs=.001)
    assert "SIN VALOR" not in printable and "DESARROLLO" not in printable
    assert printable.count(source["id"]) == 2
    assert f"RUC {row.ruc} {street}" in printable
    assert "Emisión: 28/11/2026 13:30:48" in printable
    document_name = "factura electrónica" if doc_type == "01" else "boleta de venta electrónica"
    assert printable.endswith(
        f"¡Gracias por tu visita! {source['id']} Representación impresa de la {document_name}. "
        "Consulta y descarga tu comprobante en apisunat.com/buscar"
    )
    if which("pdftoppm"):
        receipt = tmp_path / "ticket.pdf"
        receipt.write_bytes(content)
        run(["pdftoppm", "-r", "203", "-png", "-singlefile", str(receipt), str(tmp_path / "ticket")], check=True)
        with Image.open(tmp_path / "ticket.png") as bitmap:
            codes = zxingcpp.read_barcodes(bitmap, formats=zxingcpp.BarcodeFormat.QRCode)
            assert [(code.text, code.ec_level) for code in codes] == [(source["qr"], "Q")]


def test_signed_thermal_receipt_without_issuer_street():
    with ZipFile(BytesIO(archived_xml())) as archive:
        root = ElementTree.fromstring(archive.read("factura.xml"))
    address = root.find("{*}AccountingSupplierParty/{*}Party/{*}PartyLegalEntity/{*}RegistrationAddress")
    address.remove(address.find("{*}AddressLine"))
    ElementTree.SubElement(address, "AddressTypeCode").text = "0000"
    source = signed_receipt(mock_row(), ElementTree.tostring(root), embedded_pdf(SAMPLE_CODE))
    assert source["address"] == "" and source["qr"] == SUNAT_CODE
    content = render_receipt(source, {"seller": "Caja", "payment_methods": ["Efectivo"]}, 80, environment="production")
    ticket = PdfReader(BytesIO(content)).pages[0].extract_text()
    assert "F001-00000004" in ticket and "Av. Perú" not in ticket


def test_issuance_freezes_scoped_seller_and_brand_once(tenant, configured, actor, sale):
    with SessionLocal.begin() as db:
        staff = StaffMember(business_id=actor.business_id, first_name="Jorge", last_name="Pérez")
        db.add(staff)
        branch = db.scalar(select(BranchSettings).where(BranchSettings.branch_id == actor.branch_id))
        if branch is None:
            branch = BranchSettings(branch_id=actor.branch_id, business_id=actor.business_id)
            db.add(branch)
        branch.printer_config = {"paper_width_mm": 58}
        branch.customer_ticket_template = {"branding": {"footer": "Gracias por volver"}}
        db.flush()
        operator = replace(actor, staff_member_id=staff.id)
        row, body = reserve(db, operator, sale)
        payload = db.scalar(select(FiscalEvent.payload).where(FiscalEvent.document_id == row.id,
                                                               FiscalEvent.event == "issuance_reserved"))
        assert "presentation" not in row.snapshot
        assert payload["presentation"]["seller"] == "Jorge Pérez" and payload["presentation"]["width"] == 58
        assert payload["presentation"]["payment_methods"] == ["Efectivo"]
        staff.first_name = "Otro"
        branch.customer_ticket_template = {"branding": {"footer": "Otro pie"}}
        assert create_document(db, operator, body, "fiscal-once").id == row.id
        assert payload["presentation"]["footer"] == "Gracias por volver"
        assert serialize_document(db, row)["pos_thermal_width_mm"] == 58
        with pytest.raises(CodedHTTPException):
            thermal_pdf_response(db, row, 58)


def test_preview_reads_only_and_validates_image(tenant, actor):
    with SessionLocal.begin() as db:
        resp = thermal_preview_response(db, actor, ThermalPreviewInput(document_type="03", width=58))
        assert resp.media_type == "application/pdf"
        assert "MUESTRA" in PdfReader(BytesIO(resp.body)).pages[0].extract_text()
        assert not db.new and not db.dirty
    with pytest.raises(ValueError):
        ThermalPreviewInput(document_type="01", width=80, logo_data_url="https://invalid/")


@pytest.fixture
def accepted_ticket(tenant, actor):
    def create(db, environment, width=80):
        save_settings(db, actor, settings_body(environment="development"))
        branch = db.scalar(select(BranchSettings).where(BranchSettings.branch_id == actor.branch_id))
        if not branch:
            branch = BranchSettings(branch_id=actor.branch_id, business_id=actor.business_id)
            db.add(branch)
        branch.printer_config = {"paper_width_mm": width}
        seller = StaffMember(business_id=actor.business_id, first_name="Jorge", last_name="Pérez")
        order = Order(business_id=actor.business_id, branch_id=actor.branch_id, number="PRUEBA-8", folio=8,
                      status="ready", payment_status="paid", channel="takeaway", source="pos", subtotal=30,
                      discount=0, delivery_fee=0, delivery_fee_status="final", total=30, version=1)
        db.add_all([seller, order])
        db.flush()
        db.add_all([OrderItem(order_id=order.id, product_id=tenant["product_id"], product_name="Pizza",
                              quantity=1, unit_price=30, line_total=30),
                    Payment(business_id=actor.business_id, order_id=order.id, method="cash", amount=30, status="confirmed")])
        db.flush()
        row, _ = reserve(db, replace(actor, staff_member_id=seller.id), order.id, document_type="01",
                         customer={"document_type": "RUC", "document_number": "20100070970", "name": "Cliente de muestra SAC"})
        row.environment, row.local_status, row.provider_status = environment, "accepted", "ACEPTADO"
        row.provider_document_id = "documento_sintetico"
        number = f"{row.series}-{row.number:08d}"
        with ZipFile(BytesIO(archived_xml())) as zip_file:
            xml = (zip_file.read("factura.xml").replace(b"F001-00000004", number.encode())
                   .replace(b"2026-11-28", row.snapshot["issued_at"].encode()))
        pdf = embedded_pdf(SAMPLE_CODE.replace("|F001|00000004|", f"|{row.series}|{row.number:08d}|")
                           .replace("2026-11-28", row.snapshot["issued_at"]))
        return row, seller, xml, pdf
    return create


@pytest.mark.parametrize("environment", ["development", "production"])
def test_reprint_uses_reserved_name_and_leaves_official_files_intact(accepted_ticket, actor, tmp_path, monkeypatch, environment):
    monkeypatch.setenv("FISCAL_LOCAL_ROOT", str(tmp_path))
    store = ArtifactStore(tmp_path)
    with SessionLocal.begin() as db:
        row, seller, xml, pdf = accepted_ticket(db, environment)
        for kind, fmt, raw in (("xml", "", xml), ("pdf", "ticket80mm", pdf)):
            if environment == "production":
                stored = dict(storage_path="postgres", content=raw, sha256=sha256(raw).hexdigest(), byte_size=len(raw))
            else:
                stored = store.put(actor.business_id, actor.branch_id, row.id, kind, raw, fmt)
            db.add(FiscalArtifact(document_id=row.id, kind=kind, format=fmt, media_type="application/octet-stream", **stored))
        db.flush()
        seller.first_name = "Relevo"
        db.flush()
        assert serialize_document(db, row)["pos_thermal_available"] is True
        response = thermal_pdf_response(db, row, 58)
        assert ("DESARROLLO" in response.headers["Content-Disposition"]) == (environment == "development")
        output = response.body
        assert output == thermal_pdf_response(db, row, 58).body
        printed = PdfReader(BytesIO(output)).pages[0].extract_text()
        assert "Jorge Pérez" in printed
        assert ("DESARROLLO" in printed) == (environment == "development")
        assert ("apisunat.com/buscar" in printed) == (environment == "production")
        for local_status, provider_status in [("queued", None), ("processing", "PENDIENTE"), ("rejected", "RECHAZADO")]:
            row.local_status, row.provider_status = local_status, provider_status
            with pytest.raises(CodedHTTPException, match="original"):
                thermal_pdf_response(db, row, 58)
        row.local_status, row.provider_status = "accepted", "ACEPTADO"
        files = list(db.scalars(select(FiscalArtifact).where(FiscalArtifact.document_id == row.id)))
        for file in files:
            saved = file.content if environment == "production" else store.read(file.storage_path, file.sha256)
            assert saved == (pdf if file.kind == "pdf" else xml)
        event = db.scalar(select(FiscalEvent).where(FiscalEvent.document_id == row.id, FiscalEvent.event == "issuance_reserved"))
        event.payload = {key: value for key, value in event.payload.items() if key != "presentation"}
        db.flush()
        assert serialize_document(db, row)["pos_thermal_available"] is False
        with pytest.raises(CodedHTTPException, match="original"):
            thermal_pdf_response(db, row, 80)


@pytest.mark.parametrize("width,first_unavailable", [(58, False), (80, False), (80, True)])
def test_accepted_ticket_prints_before_a4_a5_or_cdr_and_reuses_archives(accepted_ticket, monkeypatch, width, first_unavailable):
    with SessionLocal.begin() as db:
        row, _, xml, pdf = accepted_ticket(db, "production", width)
        document_id, filename = row.id, row.file_name
    preferred = f"ticket{width}mm"
    alternate = "ticket80mm" if width == 58 else "ticket58mm"
    calls, checks = [], []
    metadata = {"status": "ACEPTADO", "fileName": filename, "xml": "xml"}
    xml_started, preferred_started = Event(), Event()

    def download(kind, **kwargs):
        calls.append(kind)
        if kind == "xml":
            xml_started.set()
            assert preferred_started.wait(3), "XML and the first ticket must download concurrently"
        return xml if kind == "xml" else b"<CDR/>"

    def get_pdf(provider_id, fmt, name):
        assert provider_id == "documento_sintetico" and name == filename
        calls.append(fmt)
        if fmt == preferred:
            preferred_started.set()
            assert xml_started.wait(3)
        if fmt == preferred and first_unavailable and "cdr" not in metadata:
            raise ProviderError("INVALID_PDF_RESPONSE")
        if fmt == ("A4" if first_unavailable else alternate) and not checks:
            with SessionLocal() as db:
                sale = db.get(FiscalDocument, document_id)
                status = serialize_document(db, sale)
                assert status["pos_thermal_available"] and status["pos_thermal_width_mm"] == width
                saved = {(file["kind"], file["format"]) for file in status["artifacts"]}
                assert saved == {("xml", ""), ("pdf", alternate if first_unavailable else preferred)}
                for requested in (58, 80):
                    printed = PdfReader(BytesIO(thermal_pdf_response(db, sale, requested).body)).pages[0].extract_text()
                    assert "Jorge Pérez" in printed and "apisunat.com/buscar" in printed
            checks.append(fmt)
        return pdf

    monkeypatch.setattr(worker, "download_provider_artifact", download)
    provider = SimpleNamespace(get_by_id=lambda _: metadata, get_pdf=get_pdf)
    with pytest.raises(ProviderError, match="PROVIDER_ARTIFACT_PENDING"):
        worker.save_artifacts(SessionLocal, document_id, provider)
    assert checks and set(calls[:2]) == {"xml", preferred} and calls[2:] == [alternate, "A4", "A5"]
    metadata["cdr"] = "cdr"
    calls.clear()
    worker.save_artifacts(SessionLocal, document_id, provider)
    assert calls == ([preferred, "cdr"] if first_unavailable else ["cdr"])
    provider.get_by_id = lambda _: pytest.fail("All archives already exist")
    worker.save_artifacts(SessionLocal, document_id, provider)


def test_thermal_download_stops_immediately_for_provider_rate_limit(accepted_ticket, monkeypatch):
    with SessionLocal.begin() as db:
        row, _, xml, _ = accepted_ticket(db, "production", 58)
        document_id, filename = row.id, row.file_name
    calls = []
    def rate_limit(provider_id, fmt, name):
        calls.append(fmt)
        raise ProviderError("PROVIDER_RATE_LIMIT", retryable=True)
    metadata = {"status": "ACEPTADO", "fileName": filename, "xml": "xml", "cdr": "cdr"}
    provider = SimpleNamespace(get_by_id=lambda _: metadata, get_pdf=rate_limit)
    monkeypatch.setattr(worker, "download_provider_artifact", lambda name, **kwargs: xml)
    with pytest.raises(ProviderError, match="PROVIDER_RATE_LIMIT"):
        worker.save_artifacts(SessionLocal, document_id, provider)
    assert calls == ["ticket58mm"]
    with SessionLocal() as db:
        status = serialize_document(db, db.get(FiscalDocument, document_id))
        assert not status["pos_thermal_available"] and [file["kind"] for file in status["artifacts"]] == ["xml"]


@pytest.fixture
def recent_acceptance(accepted_ticket):
    with SessionLocal.begin() as db:
        row, _, xml, pdf = accepted_ticket(db, "production")
        issuer = db.get(FiscalIssuer, row.issuer_id)
        issuer.provider_persona_id, issuer.environment = "test-signer", "production"
        metadata = {"status": "ACEPTADO", "fileName": row.file_name, "personaId": issuer.provider_persona_id,
                    "production": True, "xml": "original-xml", "cdr": "original-cdr"}
        attempt = FiscalAttempt(document_id=row.id, kind="poll", attempt_number=1,
            request={"documentId": row.provider_document_id}, finished_at=datetime.now(timezone.utc),
            outcome="received", response=metadata)
        db.add(attempt)
        db.flush()
        return row.id, attempt.id, metadata, xml, pdf


@pytest.mark.parametrize("mismatch", ["documentId", "fileName", "production", "personaId", "expired", "retry", "pending"])
def test_only_recent_successful_bound_acceptance_can_supply_artifact_links(recent_acceptance, mismatch):
    doc_id, attempt_id, metadata, _, _ = recent_acceptance
    settings = SimpleNamespace(lease_seconds=90)
    with SessionLocal.begin() as db:
        row, attempt = db.get(FiscalDocument, doc_id), db.get(FiscalAttempt, attempt_id)
        assert worker._recent_accepted_metadata(db, row, settings) == metadata
        if mismatch == "documentId":
            attempt.request = {"documentId": "different-document"}
        elif mismatch == "expired":
            attempt.finished_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        elif mismatch == "retry":
            attempt.kind = "artifacts"
        elif mismatch == "pending":
            attempt.response = {**metadata, "status": "PENDIENTE"}
        else:
            attempt.response = {**metadata, mismatch: False if mismatch == "production" else "other-identity"}
        db.flush()
        assert worker._recent_accepted_metadata(db, row, settings) is None


def test_expired_cdn_url_preserves_good_pdf_then_retries_only_missing_files(recent_acceptance, monkeypatch):
    doc_id, _, metadata, xml, pdf = recent_acceptance
    formats, notices = [], []
    def get_pdf(_, fmt, __):
        formats.append(fmt)
        return pdf

    def download(url, **kwargs):
        if url == "original-xml":
            raise ProviderError("ARTIFACT_DOWNLOAD_FAILED")
        return xml if url == "refreshed-xml" else b"<CDR/>"

    def updated(document_id):
        assert document_id == doc_id
        with SessionLocal() as db:
            state = serialize_document(db, db.get(FiscalDocument, document_id))
            notices.append((state["pos_thermal_available"], {a["format"] or a["kind"] for a in state["artifacts"]}))

    provider = SimpleNamespace(get_pdf=get_pdf, get_by_id=lambda _: pytest.fail("Use the just-confirmed acceptance"))
    monkeypatch.setattr(worker, "download_provider_artifact", download)
    monkeypatch.setattr(worker, "notify_print_update", updated)
    with pytest.raises(ProviderError, match="ARTIFACT_DOWNLOAD_FAILED") as error:
        worker.save_artifacts(SessionLocal, doc_id, provider)
    assert error.value.retryable and formats == ["ticket80mm"] and notices == [(False, {"ticket80mm"})]
    with SessionLocal.begin() as db:
        db.add(FiscalAttempt(document_id=doc_id, kind="artifacts", attempt_number=1,
            request={}, finished_at=datetime.now(timezone.utc), outcome="error"))
    provider.get_by_id = lambda _: {**metadata, "xml": "refreshed-xml"}
    worker.save_artifacts(SessionLocal, doc_id, provider)
    assert formats == ["ticket80mm", "ticket58mm", "A4", "A5"]
    assert len(notices) == 5 and notices[1] == (True, {"ticket80mm", "xml"})
    assert [files - notices[i-1][1] for i, (_, files) in enumerate(notices) if i >= 2] == [
        {"ticket58mm"}, {"cdr", "A4"}, {"A5"}]
    worker.save_artifacts(SessionLocal, doc_id, provider)
    assert len(notices) == 5


@pytest.mark.parametrize("terminal", ["ACEPTADO", "RECHAZADO", "EXCEPCION"])
def test_status_wake_after_durable_terminal_transition_only(accepted_ticket, tmp_path, monkeypatch, terminal):
    with SessionLocal.begin() as db:
        row, _, _, _ = accepted_ticket(db, "development")
        row.local_status, row.provider_status = "pending", "PENDIENTE"
        doc_id, filename, external_id = row.id, row.file_name, row.provider_document_id
        db.scalar(select(FiscalJob).where(FiscalJob.document_id == doc_id)).kind = "poll"
    observed = []
    def on_change(document_id):
        with SessionLocal() as db:
            observed.append(db.get(FiscalDocument, document_id).provider_status)
    monkeypatch.setattr(worker, "notify_print_update", on_change)
    now = datetime.now(timezone.utc) + timedelta(seconds=1)
    monkeypatch.setattr(worker, "_now", lambda: now)
    states = iter(("PENDIENTE", terminal))
    provider = SimpleNamespace(get_by_id=lambda _: {"status": next(states), "fileName": filename})
    settings = worker.FiscalSettings(enabled=True, root=tmp_path)
    assert worker.run_once(SessionLocal, lambda _: provider, settings)
    assert observed == []
    now += timedelta(minutes=5)
    assert worker.run_once(SessionLocal, lambda _: provider, settings)
    assert observed == [terminal]
    with SessionLocal() as db:
        attempts = list(db.scalars(select(FiscalAttempt).where(FiscalAttempt.document_id == doc_id)))
        assert len(attempts) == 2 and all(attempt.request["documentId"] == external_id for attempt in attempts)


@pytest.mark.parametrize("environment", ["development", "production"])
def test_pending_ticket_is_atomic_reprintable_and_revoked_after_rejection(accepted_ticket, tmp_path, monkeypatch, environment):
    from app.fiscal import api
    monkeypatch.setenv("FISCAL_LOCAL_ROOT", str(tmp_path))
    settings = worker.FiscalSettings(enabled=True, root=tmp_path)
    with SessionLocal.begin() as db:
        row, _, xml, pdf = accepted_ticket(db, environment)
        row.local_status, row.provider_status = "pending", "PENDIENTE"
        doc_id, provider_id, filename = row.id, row.provider_document_id, row.file_name
    metadata = {"status": "PENDIENTE", "fileName": filename, "xml": "mock-xml"}
    reads, notices = [], []
    def get_pdf(identifier, fmt, name):
        reads.append((identifier, fmt, name))
        return pdf
    provider = SimpleNamespace(get_pdf=get_pdf)
    monkeypatch.setattr(worker, "notify_print_update", notices.append)
    monkeypatch.setattr(worker, "_download_link", lambda url, settings: xml)
    worker.save_pending_ticket(SessionLocal, doc_id, provider_id, metadata, provider, settings)
    assert not notices  # XML with only DigestValue is a draft.
    xml = xml.replace(b"</ds:Signature>", b"<ds:SignatureValue>c2lnbmF0dXJl</ds:SignatureValue></ds:Signature>")
    worker.save_pending_ticket(SessionLocal, doc_id, provider_id, metadata, provider, settings)
    worker.save_pending_ticket(SessionLocal, doc_id, provider_id, metadata, provider, settings)
    assert notices == [doc_id] and reads == [(provider_id, "ticket80mm", filename)] * 2
    with SessionLocal.begin() as db:
        document = db.get(FiscalDocument, doc_id)
        result = serialize_document(db, document)
        assert result["pos_thermal_available"] and result["print_wait_supported"]
        assert (result["local_status"], result["provider_status"]) == ("pending", "PENDIENTE")
        assert [file["kind"] for file in result["artifacts"]] == ["xml"]
        early = thermal_pdf_response(db, document, 80).body
        assert early.startswith(b"%PDF-") and thermal_pdf_response(db, document, 80).body == early
        proof = db.scalar(select(FiscalArtifact).where(FiscalArtifact.kind == "pdf"))
        monkeypatch.setattr(api, "sales_document", lambda *args: document)
        for state, provider_state in (("pending", "PENDIENTE"), ("exception", "EXCEPCION"), ("rejected", "RECHAZADO")):
            document.local_status, document.provider_status = state, provider_state
            with pytest.raises(CodedHTTPException):
                api.artifact(doc_id, proof.id, None, db)
            if state != "pending":
                assert not serialize_document(db, document)["pos_thermal_available"]
                with pytest.raises(CodedHTTPException):
                    thermal_pdf_response(db, document, 80)
        assert db.query(FiscalJob).count() == 1 and db.query(FiscalAttempt).count() == 0


def test_late_pending_download_cannot_publish_after_rejection(accepted_ticket, tmp_path, monkeypatch):
    with SessionLocal.begin() as db:
        row, _, xml, pdf = accepted_ticket(db, "development")
        row.local_status, row.provider_status = "pending", "PENDIENTE"
        doc_id, provider_id, filename = row.id, row.provider_document_id, row.file_name
    def download(url, settings):
        with SessionLocal.begin() as db:
            document = db.get(FiscalDocument, doc_id)
            document.local_status, document.provider_status = "rejected", "RECHAZADO"
        return xml.replace(b"</ds:Signature>", b"<ds:SignatureValue>c2ln</ds:SignatureValue></ds:Signature>")
    monkeypatch.setattr(worker, "_download_link", download)
    monkeypatch.setattr(worker, "notify_print_update", lambda _: pytest.fail("Late evidence became printable"))
    worker.save_pending_ticket(SessionLocal, doc_id, provider_id, {"status": "PENDIENTE", "fileName": filename, "xml": "xml"},
        SimpleNamespace(get_pdf=lambda *args: pdf), worker.FiscalSettings(enabled=True, root=tmp_path))
    with SessionLocal() as db:
        assert db.query(FiscalArtifact).count() == 0


def test_pending_probe_runs_after_poll_commit_without_resubmitting(accepted_ticket, tmp_path, monkeypatch):
    with SessionLocal.begin() as db:
        row, _, xml, pdf = accepted_ticket(db, "development")
        row.local_status, row.provider_status = "pending", "PENDIENTE"
        doc_id, external_id, filename = row.id, row.provider_document_id, row.file_name
        db.scalar(select(FiscalJob).where(FiscalJob.document_id == row.id)).kind = "poll"
    queue, requests = [], []
    def by_id(identifier):
        requests.append(identifier)
        return {"status": "PENDIENTE", "fileName": filename, "xml": "xml"}
    def get_pdf(identifier, fmt, name):
        requests.append(identifier)
        return pdf
    monkeypatch.setattr(worker, "_download_link", lambda *args: xml.replace(b"</ds:Signature>",
        b"<ds:SignatureValue>c2ln</ds:SignatureValue></ds:Signature>"))
    only_reads = SimpleNamespace(get_by_id=by_id, get_pdf=get_pdf)
    settings = worker.FiscalSettings(enabled=True, development_network_allowed=True, root=tmp_path)
    assert worker.run_once(SessionLocal, lambda _: only_reads, settings,
                          on_pending_ticket=lambda identifier, fn: queue.append((identifier, fn)))
    assert len(queue) == 1 and queue[0][0] == doc_id and requests == [external_id]
    with SessionLocal() as db:
        job = db.scalar(select(FiscalJob))
        assert (job.kind, job.status) == ("poll", "queued") and db.query(FiscalArtifact).count() == 0
    queue[0][1]()
    with SessionLocal() as db:
        row = db.get(FiscalDocument, doc_id)
        assert serialize_document(db, row)["pos_thermal_available"]
        assert row.local_status == "pending" and requests == [external_id] * 2
        assert db.query(FiscalAttempt).one().kind == "poll"
