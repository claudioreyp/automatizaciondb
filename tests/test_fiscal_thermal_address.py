from io import BytesIO
from xml.etree import ElementTree
from zipfile import ZipFile

from pypdf import PdfReader, PdfWriter
import pytest
from reportlab.pdfgen.canvas import Canvas

from app.fiscal.thermal_source import signed_receipt
from test_fiscal_thermal import SAMPLE_CODE, archived_xml, embedded_pdf, mock_row


def receipt_xml(doc_type="01", series="F001", street=None):
    with ZipFile(BytesIO(archived_xml())) as archive:
        root = ElementTree.fromstring(archive.read("factura.xml"))
    root.find("{*}InvoiceTypeCode").text = doc_type
    root.find("{*}ID").text = f"{series}-00000004"
    address = root.find("{*}AccountingSupplierParty/{*}Party/{*}PartyLegalEntity/{*}RegistrationAddress")
    if street:
        address.find("{*}AddressLine/{*}Line").text = street
    else:
        address.remove(address.find("{*}AddressLine"))
    ElementTree.SubElement(address, "AddressTypeCode").text = "0000"
    return ElementTree.tostring(root)


def provider_ticket(lines, code=SAMPLE_CODE):
    overlay = BytesIO()
    canvas = Canvas(overlay)
    text = canvas.beginText(20, 750)
    for line in lines:
        text.textLine(line)
    canvas.drawText(text)
    canvas.save()
    writer = PdfWriter(clone_from=BytesIO(embedded_pdf(code)))
    writer.pages[0].merge_page(PdfReader(overlay).pages[0])
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize(("doc_type", "series", "heading"), [
    ("01", "F001", "FACTURA ELECTRÓNICA"),
    ("03", "B001", "BOLETA DE VENTA ELECTRÓNICA"),
])
def test_signed_xml_then_matching_provider_header_then_frozen_profile(doc_type, series, heading):
    row = mock_row()
    row.document_type, row.series = doc_type, series
    row.snapshot["issuer"].update(ruc=row.ruc, address="Av. de la ficha 2")
    doc_id = f"{series}-00000004"
    xml = receipt_xml(doc_type, series)
    code = SAMPLE_CODE.replace("|01|F001|", f"|{doc_type}|{series}|")
    pdf = provider_ticket(["Restaurante de muestra", f"RUC {row.ruc}", "JR. CERRO NRO. 140",
                           "INT. C URB. EL CENTRO", "==============", heading, doc_id,
                           "RUC: 20100070970", "DIRECCIÓN: CALLE DEL CLIENTE"], code)
    assert signed_receipt(row, xml, pdf)["address"] == "JR. CERRO NRO. 140 INT. C URB. EL CENTRO"
    xml_with_street = receipt_xml(doc_type, series, "Jr. del XML 1")
    assert signed_receipt(row, xml_with_street, pdf)["address"] == "Jr. del XML 1"
    assert signed_receipt(row, xml, embedded_pdf(code))["address"] == "Av. de la ficha 2"


@pytest.mark.parametrize(("ruc", "number", "header_line"), [
    ("20999999999", "F001-00000004", "Av. de otro emisor"),
    ("20100070970", "F002-00000004", "Av. de otra sucursal"),
    ("20100070970", "F001-00000004", "DIRECCIÓN DEL CLIENTE: Calle 70"),
])
def test_unrecognized_header_and_wrong_issuer_snapshot_never_supply_an_address(ruc, number, header_line):
    row = mock_row()
    row.snapshot["issuer"].update(ruc="20999999999", address="Av. de otro emisor")
    pdf = provider_ticket(["Restaurante de muestra", f"RUC {ruc}", header_line, "======",
                           "FACTURA ELECTRÓNICA", number, "DIRECCIÓN DEL CLIENTE: Calle 42"])
    assert signed_receipt(row, receipt_xml(), pdf)["address"] == ""
