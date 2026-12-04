"""Pure mapper for the APISUNAT generator's verified 01/03/07/08 JSON contract.

The official sanitized examples are kept under tests/fixtures/apisunat. Only
their observed PEN, paid-at-issue contracts are enabled here, including
operation 0113 for a Nuevo RUS boleta.
Reduced10.5% requires explicit eligibility and issue year2026. Mixed rates and
other affectations remain blocked pending their own verified examples.
The immutable fiscal snapshot is the source of all commercial amounts. Missing
contracts remain closed; this module never consults a provider or edits a sale.
"""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import re
from zoneinfo import ZoneInfo


CENT = Decimal("0.01")
UNIT_PRECISION = Decimal("0.0000000001")
LIMA = ZoneInfo("America/Lima")


def _closed():
    raise ValueError("CONTRACT_UNVERIFIED")


def _decimal(value, *, money=False):
    # Reject floats at the mapper boundary, including integral-looking floats.
    if not isinstance(value, (str, Decimal, int)) or isinstance(value, bool):
        _closed()
    try:
        result = Decimal(value)
    except (InvalidOperation, ValueError):
        _closed()
    if not result.is_finite() or result < 0 or result > Decimal("99999999.99"):
        _closed()
    if money and result != result.quantize(CENT):
        _closed()
    return result


def _number(value):
    return format(value, "f")


def _money(value):
    return _number(value.quantize(CENT, rounding=ROUND_HALF_UP))


def _text(value):
    return {"_text": value}


def _amount(value):
    return {"_attributes": {"currencyID": "PEN"}, "_text": _money(value)}


def _required(value):
    if not isinstance(value, str) or not value.strip():
        _closed()
    return value.strip()


def _under_thousand(number):
    small = ("CERO", "UNO", "DOS", "TRES", "CUATRO", "CINCO", "SEIS", "SIETE", "OCHO", "NUEVE",
             "DIEZ", "ONCE", "DOCE", "TRECE", "CATORCE", "QUINCE", "DIECISÉIS", "DIECISIETE",
             "DIECIOCHO", "DIECINUEVE", "VEINTE", "VEINTIUNO", "VEINTIDÓS", "VEINTITRÉS",
             "VEINTICUATRO", "VEINTICINCO", "VEINTISÉIS", "VEINTISIETE", "VEINTIOCHO", "VEINTINUEVE")
    if number < 30:
        return small[number]
    if number < 100:
        tens = {3: "TREINTA", 4: "CUARENTA", 5: "CINCUENTA", 6: "SESENTA", 7: "SETENTA", 8: "OCHENTA", 9: "NOVENTA"}
        quotient, remainder = divmod(number, 10)
        return tens[quotient] + (" Y " + small[remainder] if remainder else "")
    if number == 100:
        return "CIEN"
    quotient, remainder = divmod(number, 100)
    hundreds = {1: "CIENTO", 2: "DOSCIENTOS", 3: "TRESCIENTOS", 4: "CUATROCIENTOS", 5: "QUINIENTOS",
                6: "SEISCIENTOS", 7: "SETECIENTOS", 8: "OCHOCIENTOS", 9: "NOVECIENTOS"}
    return hundreds[quotient] + (" " + _under_thousand(remainder) if remainder else "")


def _apocopate(value):
    if value.endswith("VEINTIUNO"):
        return value[:-9] + "VEINTIÚN"
    if value.endswith(" Y UNO"):
        return value[:-6] + " Y UN"
    if value.endswith("UNO"):
        return value[:-3] + "UN"
    return value


def _integer_words(number):
    if number < 1000:
        return _under_thousand(number)
    if number < 1000000:
        quotient, remainder = divmod(number, 1000)
        prefix = "MIL" if quotient == 1 else _apocopate(_under_thousand(quotient)) + " MIL"
        return prefix + (" " + _under_thousand(remainder) if remainder else "")
    quotient, remainder = divmod(number, 1000000)
    prefix = "UN MILLÓN" if quotient == 1 else _apocopate(_integer_words(quotient)) + " MILLONES"
    return prefix + (" " + _integer_words(remainder) if remainder else "")


def _legend(total):
    cents = int(total * 100)
    whole, fraction = divmod(cents, 100)
    return f"{_integer_words(whole)} CON {fraction:02d}/100 SOLES"


def _scheme():
    return {"cbc:ID": _text("1000"), "cbc:Name": _text("IGV"), "cbc:TaxTypeCode": _text("VAT")}


def _tax(base, tax, *, line=False, rate=Decimal("18")):
    category = {"cac:TaxScheme": _scheme()}
    if line:
        category = {"cbc:Percent": _text(_money(rate)), "cbc:TaxExemptionReasonCode": _text("10"), **category}
    return {"cbc:TaxAmount": _amount(tax), "cac:TaxSubtotal": [{"cbc:TaxableAmount": _amount(base),
            "cbc:TaxAmount": _amount(tax), "cac:TaxCategory": category}]}


def _customer(snapshot, document_type):
    customer = snapshot.get("customer", {})
    kind, number = customer.get("document_type"), customer.get("document_number")
    if (document_type == "03" and not any(customer.get(field) for field in ("document_type", "document_number", "name"))
            and _decimal(snapshot["total"], money=True) <= Decimal("700")):
        # Exact placeholders exported from the official SIN_DOCUMENTO example.
        return {"cac:Party": {"cac:PartyIdentification": {"cbc:ID": {
            "_attributes": {"schemeID": "-"}, "_text": "00000000"}},
            "cac:PartyLegalEntity": {"cbc:RegistrationName": _text("---")}}}
    if kind not in {"DNI", "RUC"} or not isinstance(number, str):
        _closed()
    if not re.fullmatch(r"[0-9]{8}" if kind == "DNI" else r"[0-9]{11}", number):
        _closed()
    if document_type == "01" and kind != "RUC":
        _closed()
    name = customer.get("name")
    if document_type == "03" and kind == "DNI" and not name and _decimal(snapshot["total"], money=True) <= Decimal("700"):
        name = "---"  # Exact identified-DNI, blank-name generator placeholder.
    legal = {"cbc:RegistrationName": _text(_required(name))}
    # Official generator omits RegistrationAddress when no address is entered.
    # The current snapshot intentionally has no customer-address input.
    return {"cac:Party": {"cac:PartyIdentification": {"cbc:ID": {
        "_attributes": {"schemeID": "1" if kind == "DNI" else "6"}, "_text": number}},
        "cac:PartyLegalEntity": legal}}


def create_provider_body(snapshot: dict, *, file_name: str, issue_time: datetime) -> dict:
    """Map a reserved identity and frozen snapshot; never accept arbitrary UBL."""
    try:
        return _create(snapshot, file_name=file_name, issue_time=issue_time)
    except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError, AttributeError):
        _closed()


def _create(snapshot, *, file_name, issue_time):
    if snapshot.get("environment") not in {"development", "production"} or snapshot.get("document_type") not in {"01", "03", "07", "08"}:
        _closed()
    issuer = snapshot["issuer"]
    document_type = snapshot["document_type"]
    if snapshot["environment"] == "production":
        if issuer.get("tax_regime") not in {"NRUS", "RER", "RMT", "GENERAL"} or document_type not in {"01", "03"}:
            _closed()
    nrus = issuer.get("tax_regime") == "NRUS"
    if nrus and (document_type != "03" or snapshot["customer"].get("document_type") not in {None, "DNI"}):
        _closed()
    note = document_type in {"07", "08"}
    source_type = snapshot.get("original_document_type") if note else document_type
    reference = None
    if note:
        reference = re.fullmatch(r"([0-9]{11})-(01|03)-([FB][A-Z0-9]{3})-([0-9]{8})", snapshot.get("original_file_name") or "")
        if (not reference or reference[1] != issuer["ruc"] or reference[2] != source_type
                or not reference[3].startswith("F" if source_type == "01" else "B") or int(reference[4]) == 0
                or not snapshot.get("original_document_id")
                or snapshot.get("reason_code") != ("01" if document_type == "07" else "02")):
            _closed()
        _required(snapshot.get("reason"))
    match = re.fullmatch(r"([0-9]{11})-(01|03|07|08)-([FB][A-Z0-9]{3})-([0-9]{8})", file_name or "")
    if (not match or int(match[4]) == 0 or match[1] != issuer["ruc"] or match[2] != document_type
            or match[3] != snapshot["series"] or not match[3].startswith("F" if source_type == "01" else "B")
            or issuer.get("environment") != snapshot.get("environment") or snapshot.get("currency") != "PEN"
            or issuer.get("currency") != "PEN"):
        _closed()
    issued_at = date.fromisoformat(snapshot["issued_at"])
    if not isinstance(issue_time, datetime) or issue_time.tzinfo is None:
        _closed()
    lima_time = issue_time.astimezone(LIMA)
    if issued_at != lima_time.date():
        _closed()
    lines = snapshot["items"]
    if not isinstance(lines, list) or not lines:
        _closed()
    base_sum, tax_sum, total_sum, discount_sum = (Decimal("0") for _ in range(4))
    delivery_fee = _decimal(snapshot["delivery_fee"], money=True)
    delivery_count = 0
    rates_seen = set()
    invoice_lines = []
    quantity_key = {"01": "cbc:InvoicedQuantity", "03": "cbc:InvoicedQuantity",
                    "07": "cbc:CreditedQuantity", "08": "cbc:DebitedQuantity"}[document_type]
    for index, item in enumerate(lines, 1):
        product_unit = (isinstance(item.get("product_id"), int) and not isinstance(item["product_id"], bool)
                        and item["product_id"] > 0)
        if nrus:
            # A consolidated sale has no item-level tax assignment in the POS.
            # Never reinterpret previously frozen ordinary IGV as a Nuevo RUS sale.
            if item["affectation"] is not None or item["tax_rate"] is not None:
                _closed()
            rate = Decimal("0")
        else:
            rate = _decimal(item["tax_rate"])
            if item.get("affectation") != "10" or rate not in {Decimal("18"), Decimal("10.5")}:
                _closed()
        if rate == Decimal("10.5") and (issuer.get("reduced_rate_verified") is not True or issued_at.year != 2026):
            _closed()
        rates_seen.add(rate)
        if len(rates_seen) > 1:
            _closed()  # Mixed-rate aggregation has no verified generator example.
        quantity = _decimal(item["quantity"])
        gross = _decimal(item["gross_amount"], money=True)
        discount = _decimal(item["discount"], money=True)
        base = _decimal(item["net_amount"], money=True)
        tax = _decimal(item["tax_amount"], money=True)
        total = _decimal(item["total"], money=True)
        if quantity <= 0 or total <= 0 or gross - discount != total or base + tax != total:
            _closed()
        # The immutable service adds exactly one un-discounted delivery concept
        # with both IDs absent. No customer text or item description is used.
        no_ids = item.get("product_id") is None and item.get("order_item_id") is None
        is_delivery = no_ids and delivery_fee > 0 and quantity == 1 and total == delivery_fee and discount == 0
        value_adjustment = document_type == "08" and no_ids and quantity == 1 and len(lines) == 1 and delivery_fee == 0
        if is_delivery:
            delivery_count += 1
            unit = "ZZ"
        elif product_unit or value_adjustment:
            unit = "NIU"
        else:
            _closed()
        with localcontext() as context:
            context.prec = 40
            exact_base = total / (Decimal("1") + rate / Decimal("100"))
            if exact_base.quantize(CENT, rounding=ROUND_HALF_UP) != base:
                _closed()
            net_unit = (exact_base / quantity).quantize(UNIT_PRECISION, rounding=ROUND_HALF_UP)
            gross_unit = (total / quantity).quantize(UNIT_PRECISION, rounding=ROUND_HALF_UP)
            # The observed generator uses ten decimal places for unit prices.
            # If that precision cannot reproduce a frozen line, do not silently
            # change its commercial or tax amount to fit the provider payload.
            if ((net_unit * quantity).quantize(CENT, rounding=ROUND_HALF_UP) != base
                    or (gross_unit * quantity).quantize(CENT, rounding=ROUND_HALF_UP) != total):
                _closed()
        invoice_lines.append({"cbc:ID": _text(str(index)),
            quantity_key: {"_attributes": {"unitCode": unit}, "_text": _number(quantity)},
            "cbc:LineExtensionAmount": _amount(base),
            "cac:PricingReference": {"cac:AlternativeConditionPrice": {"cbc:PriceAmount": {
                "_attributes": {"currencyID": "PEN"}, "_text": _number(gross_unit)}, "cbc:PriceTypeCode": _text("01")}},
            "cac:TaxTotal": _tax(base, tax, line=True, rate=rate),
            "cac:Item": {"cbc:Description": _text(_required(item["description"]))},
            "cac:Price": {"cbc:PriceAmount": {"_attributes": {"currencyID": "PEN"}, "_text": _number(net_unit)}}})
        base_sum += base
        tax_sum += tax
        total_sum += total
        discount_sum += discount
    total = _decimal(snapshot["total"], money=True)
    # For NRUS the POS has no ordinary taxable base. The 0113 generator uses
    # the full line value in the UBL base, with a zero IGV amount.
    expected_pos_base = Decimal("0") if nrus else base_sum
    if (expected_pos_base != _decimal(snapshot["taxable_base"], money=True)
            or tax_sum != _decimal(snapshot["tax_amount"], money=True) or total_sum != total
            or discount_sum != _decimal(snapshot["discount"], money=True)
            or delivery_count != (1 if delivery_fee > 0 else 0)
            or _decimal(snapshot["subtotal"], money=True) - discount_sum + delivery_fee != total):
        _closed()
    legal_name = _required(issuer["legal_name"])
    establishment = issuer.get("establishment_code", "0000")
    if not isinstance(establishment, str) or not re.fullmatch(r"[0-9]{4}", establishment):
        _closed()
    registration_address = {"cbc:AddressTypeCode": _text(establishment)}
    if issuer.get("address") or note:
        registration_address["cac:AddressLine"] = {"cbc:Line": _text(_required(issuer["address"]))}
    body = {"cbc:UBLVersionID": _text("2.1"), "cbc:CustomizationID": _text("2.0"),
        "cbc:ID": _text(f"{match[3]}-{match[4]}"), "cbc:IssueDate": _text(issued_at.isoformat()),
        "cbc:IssueTime": _text(lima_time.strftime("%H:%M:%S")),
        "cbc:Note": [{"_text": _legend(total), "_attributes": {"languageLocaleID": "1000"}}],
        "cbc:DocumentCurrencyCode": _text("PEN"),
        "cac:AccountingSupplierParty": {"cac:Party": {
            "cac:PartyIdentification": {"cbc:ID": {"_attributes": {"schemeID": "6"}, "_text": issuer["ruc"]}},
            **({} if nrus else {"cac:PartyName": {"cbc:Name": _text(legal_name)}}),
            "cac:PartyLegalEntity": {"cbc:RegistrationName": _text(legal_name), "cac:RegistrationAddress": registration_address}}},
        "cac:AccountingCustomerParty": _customer(snapshot, source_type),
        "cac:TaxTotal": _tax(base_sum, tax_sum),
    }
    if note:
        body["cac:DiscrepancyResponse"] = {"cbc:ResponseCode": _text(snapshot["reason_code"]),
                                           "cbc:Description": _text(snapshot["reason"])}
        body["cac:BillingReference"] = {"cac:InvoiceDocumentReference": {
            "cbc:ID": _text(f"{reference[3]}-{reference[4]}"), "cbc:DocumentTypeCode": _text(source_type)}}
        body["cac:LegalMonetaryTotal" if document_type == "07" else "cac:RequestedMonetaryTotal"] = {
            "cbc:PayableAmount": _amount(total)}
        body["cac:CreditNoteLine" if document_type == "07" else "cac:DebitNoteLine"] = invoice_lines
    else:
        body["cbc:InvoiceTypeCode"] = {"_attributes": {"listID": "0113" if nrus else "0101"}, "_text": document_type}
        body["cac:LegalMonetaryTotal"] = {"cbc:LineExtensionAmount": _amount(base_sum),
            "cbc:TaxInclusiveAmount": _amount(total), "cbc:PayableAmount": _amount(total)}
        body["cac:InvoiceLine"] = invoice_lines
    if document_type == "01":
        body["cac:PaymentTerms"] = [{"cbc:ID": _text("FormaPago"), "cbc:PaymentMeansID": _text("Contado")}]
    return body
