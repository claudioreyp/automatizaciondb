"""Read the accepted provider XML and compare its identity with the QR of its archived PDF."""
import base64
import re
from collections import defaultdict
from datetime import date, time
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from zipfile import ZipFile, is_zipfile

from defusedxml.ElementTree import fromstring
from pypdf import PdfReader
import zxingcpp

from .thermal_pdf import decimal_text


def required(element, path):
    value = element.findtext(path)
    if not value or not value.strip():
        raise ValueError("Campo fiscal ausente")
    return value.strip()


def xml_root(content):
    if is_zipfile(BytesIO(content)):
        with ZipFile(BytesIO(content)) as archive:
            files = [entry for entry in archive.infolist() if entry.filename.lower().endswith(".xml")]
            if len(files) != 1 or files[0].file_size > 8_000_000:
                raise ValueError("Archivo XML ambiguo o demasiado grande")
            content = archive.read(files[0])
    if len(content) > 8_000_000:
        raise ValueError("XML demasiado grande")
    return fromstring(content, forbid_dtd=True)


def verified_provider_pdf(pdf, fields, hour):
    """Verify the provider's PDF and print IssueDate as required by SEE §6.4.3."""
    canonical = "|".join(fields)
    matches = {canonical}
    if hour:
        # Archived APISUNAT PDFs also encode IssueDate and IssueTime together.
        timed = fields.copy()
        timed[6] = f"{fields[6]} {hour}"
        matches.add("|".join(timed))
    reader = PdfReader(BytesIO(pdf))
    if len(reader.pages) > 100:
        raise ValueError("Tamaño de documento no admitido")
    for page in reader.pages:
        for entry in page.images:
            image = entry.image
            if image is None or max(image.size) > 4096:
                continue
            for code in zxingcpp.read_barcodes(image.convert("L"), formats=zxingcpp.BarcodeFormat.QRCode):
                if code.valid and code.text in matches:
                    return canonical, reader.pages[0]
    raise ValueError("QR sin coincidencia entre el PDF y el XML")


def provider_header_address(page, ruc, doc_type, doc_id):
    """Read only the issuer block of a recognized APISUNAT thermal ticket."""
    try:
        lines = [" ".join(line.split()) for line in page.extract_text().splitlines() if line.strip()]
    except Exception:
        # Optional PDF text layer. The QR has already been verified independently.
        return ""
    heading = {"01": "FACTURA ELECTRÓNICA", "03": "BOLETA DE VENTA ELECTRÓNICA"}.get(doc_type)
    for index, line in enumerate(lines[:20]):
        if not re.fullmatch(r"={5,}", line):
            continue
        if lines[index + 1:index + 3] != [heading, doc_id]:
            return ""
        header = lines[:index]
        marker = f"RUC {ruc}"
        if header.count(marker) != 1:
            return ""
        address = " ".join(header[header.index(marker) + 1:])
        # Unknown headers may also carry phones, emails, or customer details.
        # Omit them instead of presenting their text as an issuer street.
        contact = r"[:@]|https?\b|www\.|\b(?:RUC|DNI|CLIENTE|TEL|TEL[EÉ]FONO|CEL|CELULAR|CORREO)\b"
        if len(address) > 300 or re.search(contact, address, re.IGNORECASE):
            return ""
        return address if any(char.isalpha() for char in address) else ""
    return ""


def line_tax_group(line, nrus):
    subtotals = line.findall("{*}TaxTotal/{*}TaxSubtotal")
    if len(subtotals) != 1:
        raise ValueError("Composición tributaria de línea no admitida")
    subtotal = subtotals[0]
    category = subtotal.find("{*}TaxCategory")
    if category is None:
        raise ValueError("Falta la categoría tributaria de la línea")
    scheme = required(category, "{*}TaxScheme/{*}ID")
    reason = required(category, "{*}TaxExemptionReasonCode")
    rate = Decimal(category.findtext("{*}Percent") or "0")
    amount = Decimal(required(subtotal, "{*}TaxAmount"))
    base = Decimal(required(subtotal, "{*}TaxableAmount"))
    if (base != Decimal(required(line, "{*}LineExtensionAmount")) or
            amount != Decimal(required(line, "{*}TaxTotal/{*}TaxAmount")) or base < 0 or amount < 0):
        raise ValueError("Impuestos de línea sin conciliar")
    if nrus:
        valid = (scheme, reason, rate, amount) == ("1000", "10", 0, 0)
    elif scheme == "1000":
        valid = reason == "10" and rate > 0
    else:
        valid = (scheme, reason) in {("9997", "20"), ("9998", "30")} and rate == 0 and amount == 0
    if not valid:
        raise ValueError("Afectación de línea no admitida")
    return (scheme, rate), base, amount


def signed_receipt(row, xml, pdf, *, require_signature_value=False):
    root = xml_root(xml)
    if root.tag != "{urn:oasis:names:specification:ubl:schema:xsd:Invoice-2}Invoice":
        raise ValueError("Tipo UBL no admitido")
    doc_id = required(root, "{*}ID")
    supplier = root.find("{*}AccountingSupplierParty/{*}Party")
    customer = root.find("{*}AccountingCustomerParty/{*}Party")
    if supplier is None or customer is None:
        raise ValueError("Faltan partes del comprobante")
    ruc = required(supplier, "{*}PartyIdentification/{*}ID")
    ident = customer.find("{*}PartyIdentification/{*}ID")
    if ident is None or not ident.text:
        raise ValueError("No se pudo identificar al adquirente")
    identity_scheme = ident.attrib["schemeID"]
    expected_customer = row.snapshot["customer"]
    if ((identity_scheme, ident.text) != ({"RUC": "6", "DNI": "1"}.get(expected_customer.get("document_type"), "-"),
                                 expected_customer.get("document_number") or "00000000")):
        raise ValueError("El adquirente difiere del documento reservado")
    if (doc_id != f"{row.series}-{row.number:08d}" or ruc != row.ruc
            or required(root, "{*}InvoiceTypeCode") != row.document_type
            or required(root, "{*}DocumentCurrencyCode") != "PEN"):
        raise ValueError("El documento difiere de la reserva")
    tax = required(root, "{*}TaxTotal/{*}TaxAmount")
    total = required(root, "{*}LegalMonetaryTotal/{*}PayableAmount")
    if Decimal(total) != Decimal(row.snapshot["total"]) or Decimal(tax) != Decimal(row.snapshot["tax_amount"]):
        raise ValueError("El importe difiere de la reserva")
    day = required(root, "{*}IssueDate")
    parsed_day = date.fromisoformat(day)
    if day != parsed_day.isoformat() or day != row.snapshot.get("issued_at", day):
        raise ValueError("Fecha de emisión sin conciliar")
    hour = (root.findtext("{*}IssueTime") or "").strip()
    printed_date = parsed_day.strftime("%d/%m/%Y")
    if hour:
        printed_date += "   " + time.fromisoformat(hour).strftime("%H:%M:%S")
    ds = "{http://www.w3.org/2000/09/xmldsig#}"
    if require_signature_value:
        # For early printing we rely on the authenticated provider's signed XML.
        # A digest in an unsigned draft is not enough, even when its QR matches.
        reference = root.findall(f".//{ds}Signature")
        if len(reference) != 1:
            raise ValueError("Firma XML ausente o ambigua")
        signature = "".join(required(reference[0], f"{ds}SignatureValue").split())
        if not base64.b64decode(signature, validate=True):
            raise ValueError("Falta el valor de firma del emisor")
    digests = root.findall(f".//{ds}Signature/{ds}SignedInfo/{ds}Reference[@URI='']/{ds}DigestValue")
    if len(digests) != 1 or not digests[0].text:
        raise ValueError("Falta referencia firmada al comprobante")
    digest = digests[0].text.strip()
    if len(digest) > 128 or not base64.b64decode(digest, validate=True):
        raise ValueError("Valor resumen no válido")
    qr, header_page = verified_provider_pdf(pdf, [ruc, row.document_type, row.series, f"{row.number:08d}",
                                                  tax, total, day, identity_scheme, ident.text, digest], hour)
    issuer = row.snapshot["issuer"]
    nrus = issuer["tax_regime"] == "NRUS"
    address = (supplier.findtext("{*}PartyLegalEntity/{*}RegistrationAddress/{*}AddressLine/{*}Line") or "").strip()
    if not address:
        address = provider_header_address(header_page, ruc, row.document_type, doc_id)
    if not address and issuer.get("ruc") == ruc:
        # This profile belongs to the issuing branch and was frozen with the sale.
        address = (issuer.get("address") or "").strip()
    items = []
    bases, taxes = defaultdict(Decimal), defaultdict(Decimal)
    for item in root.findall("{*}InvoiceLine"):
        (scheme, rate), base, line_tax = line_tax_group(item, nrus)
        qty = Decimal(required(item, "{*}InvoicedQuantity"))
        unit = Decimal(required(item, "{*}PricingReference/{*}AlternativeConditionPrice/{*}PriceAmount"))
        if qty <= 0 or unit < 0 or (unit*qty).quantize(Decimal(".01"), rounding=ROUND_HALF_UP) != base + line_tax:
            raise ValueError("Precio de venta, descuentos o redondeo de línea sin conciliar")
        bases[scheme] += base
        taxes[scheme, rate] += line_tax
        items.append({"qty": qty, "description": required(item, "{*}Item/{*}Description"), "price": unit,
                      "total": base + line_tax})
    if (not items or sum(item["total"] for item in items) != Decimal(total)
            or sum(taxes.values()) != Decimal(tax)
            or sum(bases.values()) != Decimal(required(root, "{*}LegalMonetaryTotal/{*}LineExtensionAmount"))
            or nrus and row.document_type != "03"):
        raise ValueError("Las líneas no concilian con los totales del documento")
    summary = [(label, bases[scheme]) for scheme, label in
               (("1000", "Op. gravada"), ("9997", "Op. exonerada"), ("9998", "Op. inafecta")) if scheme in bases]
    summary.extend((f"IGV ({decimal_text(rate)}%)", amount) for (scheme, rate), amount in sorted(taxes.items()) if scheme == "1000")
    discount = Decimal(row.snapshot.get("discount", "0"))
    if discount and (Decimal(row.snapshot["subtotal"]) - discount + Decimal(row.snapshot["delivery_fee"]) != Decimal(total)
                     or discount < 0):
        raise ValueError("Descuento comercial sin conciliar")
    return {"id": doc_id, "type": row.document_type, "issuer_name": required(supplier, "{*}PartyLegalEntity/{*}RegistrationName"),
            "ruc": ruc, "address": address,
            "customer_name": required(customer, "{*}PartyLegalEntity/{*}RegistrationName") if identity_scheme != "-" else "",
            "customer_doc": f"{'RUC' if identity_scheme == '6' else 'DNI'} {ident.text}" if identity_scheme != "-" else "",
            "items": items, "tax_summary": summary, "nrus": nrus, "discount_included": discount,
            "total": total, "datetime": printed_date,
            "legend": root.findtext("{*}Note[@languageLocaleID='1000']"),
            "terms": root.findtext("{*}PaymentTerms/{*}PaymentMeansID"), "qr": qr}
