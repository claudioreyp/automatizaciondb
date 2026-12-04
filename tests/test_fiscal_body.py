"""Official generator contract mapping, entirely offline and without credentials."""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.fiscal.body import _legend, create_provider_body
from app.fiscal.transport import ProviderError
from app.fiscal.worker import _body


FIXTURES = Path(__file__).parent / "fixtures" / "apisunat"


def snapshot(kind="03"):
    invoice_customer = kind in {"01", "07", "08"}
    data = {"order_id": 1, "order_folio": 1, "order_version": 1,
        "document_type": kind, "environment": "development", "series": {"01": "F001", "03": "B001", "07": "FC01", "08": "FD01"}[kind],
        "series_id": 1, "issued_at": "2026-11-07", "currency": "PEN",
        "issuer": {"environment": "development", "ruc": "20100070970", "legal_name": "EMISOR DE PRUEBA S.A.C.",
                   "address": "DOMICILIO FISCAL DE PRUEBA", "ubigeo": "150101", "currency": "PEN"},
        "customer": {"document_type": "RUC" if invoice_customer else "DNI",
                     "document_number": "20100070970" if invoice_customer else "00000000",
                     "name": "CLIENTE DE PRUEBA S.A.C." if invoice_customer else "CLIENTE DE PRUEBA", "email": None},
        "items": [{"description": "PRODUCTO DE PRUEBA", "quantity": "1", "unit_price": "30.00",
                   "product_id": 1, "order_item_id": 1, "gross_amount": "30.00", "discount": "0.00",
                   "net_amount": "25.42", "tax_amount": "4.58", "total": "30.00", "affectation": "10", "tax_rate": "18.00"}],
        "subtotal": "30.00", "discount": "0.00", "delivery_fee": "0.00", "taxable_base": "25.42",
        "tax_amount": "4.58", "total": "30.00"}
    if kind in {"07", "08"}:
        data.update(original_document_id="synthetic-original", original_document_type="01",
                    original_file_name="20100070970-01-F001-00000001", reason_code="01" if kind == "07" else "02",
                    reason="ANULACIÓN DE PRUEBA" if kind == "07" else "AJUSTE DE PRUEBA")
    return data


def reserved(data, time=None, **changes):
    return {"file_name": f"{data['issuer']['ruc']}-{data['document_type']}-{data['series']}-00000001",
            "issue_time": time or datetime(2026, 11, 7, 21, 37, 44, tzinfo=timezone.utc), **changes}


def assert_official(actual, expected):
    """Only numeric JSON leaves may differ in representation, never field names."""
    if isinstance(expected, dict):
        assert actual.keys() == expected.keys()
        for key in expected:
            assert_official(actual[key], expected[key])
    elif isinstance(expected, list):
        assert len(actual) == len(expected)
        for item, observed in zip(actual, expected):
            assert_official(item, observed)
    elif isinstance(expected, (int, Decimal)):
        assert isinstance(actual, str)
        assert Decimal(actual) == expected
    else:
        assert actual == expected


@pytest.mark.parametrize("kind", ["01", "03", "07", "08"])
def test_documents_match_official_generator_contract(kind):
    official = json.loads((FIXTURES / f"official-{kind}.json").read_text(encoding="utf-8-sig"), parse_float=Decimal)
    data = snapshot(kind)
    before = deepcopy(data)
    issue = datetime.fromisoformat(f"2026-11-07T{official['cbc:IssueTime']['_text']}-05:00")
    body = create_provider_body(data, **reserved(data, issue))
    # This snapshot records only the legal name, reused for the optional trade name.
    official["cac:AccountingSupplierParty"]["cac:Party"]["cac:PartyName"]["cbc:Name"]["_text"] = data["issuer"]["legal_name"]
    # Root observed the generator removing the complete customer address object
    # when its optional address is blank; our current capture has no address.
    official["cac:AccountingCustomerParty"]["cac:Party"]["cac:PartyLegalEntity"].pop("cac:RegistrationAddress", None)
    assert_official(body, official)
    assert data == before
    assert json.loads(json.dumps(body)) == body


@pytest.mark.parametrize("kind", ["01", "03"])
@pytest.mark.parametrize("code", [None, "0000", "0014"])
def test_receipt_without_issuer_street_keeps_establishment_code(kind, code):
    data = snapshot(kind)
    data["environment"] = "production"
    data["issuer"].update(environment="production", tax_regime="RMT", address="", ubigeo="")
    if code is not None:
        data["issuer"]["establishment_code"] = code
    body = create_provider_body(data, **reserved(data))
    supplier = body["cac:AccountingSupplierParty"]["cac:Party"]["cac:PartyLegalEntity"]
    assert supplier["cac:RegistrationAddress"] == {"cbc:AddressTypeCode": {"_text": code or "0000"}}


def test_discounted_multiquantities_reconcile_without_double_subtraction():
    data = snapshot()
    data.update(subtotal="33.00", discount="3.00")
    data["items"][0].update(quantity="3.000", unit_price="11.00", gross_amount="33.00", discount="3.00")
    body = create_provider_body(data, **reserved(data))
    line = body["cac:InvoiceLine"][0]
    assert line["cbc:InvoicedQuantity"]["_text"] == "3.000"
    assert line["cac:PricingReference"]["cac:AlternativeConditionPrice"]["cbc:PriceAmount"]["_text"] == "10.0000000000"
    assert line["cac:Price"]["cbc:PriceAmount"]["_text"] == "8.4745762712"
    assert body["cac:LegalMonetaryTotal"]["cbc:PayableAmount"]["_text"] == "30.00"
    assert body["cac:TaxTotal"]["cbc:TaxAmount"]["_text"] == "4.58"


@pytest.mark.parametrize("kind", ["03", "07", "08"])
def test_legacy_nrus_snapshot_never_uses_the_ordinary_igv_contract(kind):
    data = snapshot(kind)
    data["issuer"]["tax_regime"] = "NRUS"
    identity = reserved(data)
    document = SimpleNamespace(environment="development", snapshot=data, **identity)
    with pytest.raises(ProviderError) as error:
        _body(document)
    assert error.value.code == "CONTRACT_UNVERIFIED"
    assert error.value.not_sent


def nrus_snapshot():
    data = snapshot()
    data["issuer"]["tax_regime"] = "NRUS"
    data.update(taxable_base="0.00", tax_amount="0.00")
    data["items"][0].update(affectation=None, tax_rate=None, net_amount="30.00", tax_amount="0.00")
    return data


@pytest.mark.parametrize(("variant", "anonymous", "delivery"), [
    ("", False, False), ("-dni", False, False), ("-anonymous", True, False), ("-service", True, True),
])
def test_nrus_boleta_matches_official_generator(variant, anonymous, delivery):
    path = FIXTURES / f"official-03-nrus{variant}.json"
    official = json.loads(path.read_text(encoding="utf-8-sig"), parse_float=Decimal)
    supplier = official["cac:AccountingSupplierParty"]["cac:Party"]
    customer = official["cac:AccountingCustomerParty"]["cac:Party"]
    legal = supplier["cac:PartyLegalEntity"]
    line, = official["cac:InvoiceLine"]
    data = nrus_snapshot()
    data["issuer"].update(ruc=supplier["cac:PartyIdentification"]["cbc:ID"]["_text"],
                          legal_name=legal["cbc:RegistrationName"]["_text"],
                          address=legal["cac:RegistrationAddress"]["cac:AddressLine"]["cbc:Line"]["_text"])
    data["customer"] = {} if anonymous else {"document_type": "DNI",
        "document_number": customer["cac:PartyIdentification"]["cbc:ID"]["_text"], "name": None}
    # Feed only commercial inputs from the example, leaving tax fields, IDs,
    # operation code and structure to be produced and compared independently.
    total = str(official["cac:LegalMonetaryTotal"]["cbc:PayableAmount"]["_text"])
    data.update(issued_at=official["cbc:IssueDate"]["_text"], subtotal=total, total=total)
    data["items"][0].update(description=line["cac:Item"]["cbc:Description"]["_text"],
                            quantity=str(line["cbc:InvoicedQuantity"]["_text"]),
                            total=total, net_amount=total, gross_amount=total)
    if delivery:
        data.update(delivery_fee=total, subtotal="0.00")
        data["items"][0].update(order_item_id=None, product_id=None)
    data["series"], number = official["cbc:ID"]["_text"].split("-")
    instant = datetime.fromisoformat(data["issued_at"] + "T" + official["cbc:IssueTime"]["_text"] + "-05:00")
    name = f"{data['issuer']['ruc']}-03-{data['series']}-{number}"
    assert_official(create_provider_body(data, file_name=name, issue_time=instant), official)


@pytest.mark.parametrize("change", [
    lambda data: data["items"][0].update(affectation="10"),
    lambda data: data["items"][0].update(tax_rate="0"),
    lambda data: data["items"][0].update(net_amount="29.95", tax_amount="0.05"),
    lambda data: data.update(taxable_base="30.00"),
    lambda data: data["issuer"].update(tax_regime="RMT"),
    lambda data: data.update(document_type="01"),
    lambda data: data.update(document_type="07"),
    lambda data: data.update(document_type="08"),
    lambda data: data.update(customer={"document_type": "RUC", "document_number": "20100070970", "name": "Prueba"}),
])
def test_nrus_rejects_itemised_or_unverified_contracts(change):
    data = nrus_snapshot()
    change(data)
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **reserved(data))


def test_multiple_lines_use_frozen_line_rounding():
    data = snapshot()
    data["items"] = [dict(data["items"][0], quantity="1", gross_amount="0.05", unit_price="0.05",
                          net_amount="0.04", tax_amount="0.01", total="0.05") for _ in range(3)]
    data.update(subtotal="0.15", total="0.15", taxable_base="0.12", tax_amount="0.03")
    body = create_provider_body(data, **reserved(data))
    assert body["cac:TaxTotal"]["cbc:TaxAmount"]["_text"] == "0.03"
    assert body["cac:TaxTotal"]["cac:TaxSubtotal"][0]["cbc:TaxableAmount"]["_text"] == "0.12"
    assert [row["cbc:ID"]["_text"] for row in body["cac:InvoiceLine"]] == ["1", "2", "3"]


@pytest.mark.parametrize("kind", ["01", "03", "07", "08"])
def test_decimal_fractional_quantities_and_allocated_discounts_keep_frozen_money(kind):
    data = snapshot(kind)
    cases = [("0.125", "2.11", "0.02"), ("3.000", "11.21", "0.93"), ("7.001", "35.00", "1.11")]
    lines = []
    for index, (quantity, gross_value, discount_value) in enumerate(cases, 1):
        gross, discount = Decimal(gross_value), Decimal(discount_value)
        total = gross - discount
        base = (total / Decimal("1.18")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        lines.append(dict(data["items"][0], product_id=index, order_item_id=index, quantity=quantity,
                          gross_amount=f"{gross:.2f}", discount=f"{discount:.2f}", total=f"{total:.2f}",
                          net_amount=f"{base:.2f}", tax_amount=f"{total-base:.2f}"))
    data.update(items=lines, subtotal="48.32", discount="2.06", total="46.26",
                taxable_base=f"{sum(Decimal(row['net_amount']) for row in lines):.2f}",
                tax_amount=f"{sum(Decimal(row['tax_amount']) for row in lines):.2f}")
    before = deepcopy(data)
    body = create_provider_body(data, **reserved(data))
    key = {"01": "cac:InvoiceLine", "03": "cac:InvoiceLine", "07": "cac:CreditNoteLine", "08": "cac:DebitNoteLine"}[kind]
    quantity_key = {"01": "cbc:InvoicedQuantity", "03": "cbc:InvoicedQuantity", "07": "cbc:CreditedQuantity", "08": "cbc:DebitedQuantity"}[kind]
    for line, frozen in zip(body[key], lines):
        quantity = Decimal(line[quantity_key]["_text"])
        net_unit = Decimal(line["cac:Price"]["cbc:PriceAmount"]["_text"])
        gross_unit = Decimal(line["cac:PricingReference"]["cac:AlternativeConditionPrice"]["cbc:PriceAmount"]["_text"])
        assert (net_unit * quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == Decimal(frozen["net_amount"])
        assert (gross_unit * quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == Decimal(frozen["total"])
        assert Decimal(line["cac:TaxTotal"]["cbc:TaxAmount"]["_text"]) == Decimal(frozen["tax_amount"])
    assert data == before


def test_insufficient_unit_precision_fails_closed_without_changing_frozen_amounts():
    data = snapshot()
    data.update(subtotal="0.10", total="0.10", taxable_base="0.08", tax_amount="0.02")
    data["items"][0].update(quantity="12345678", unit_price="0.0000000081", gross_amount="0.10",
                          total="0.10", net_amount="0.08", tax_amount="0.02")
    before = deepcopy(data)
    # Ten decimal places would produce unit price0.0000000069, multiplying
    # back to0.0851851782 and rounding to0.09 instead of the frozen base0.08.
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **reserved(data))
    assert data == before


def test_tiny_inclusive_amount_preserves_frozen_tax_instead_of_recalculating_it():
    data = snapshot()
    data.update(subtotal="0.03", total="0.03", taxable_base="0.03", tax_amount="0.00")
    data["items"][0].update(gross_amount="0.03", unit_price="0.03", total="0.03", net_amount="0.03", tax_amount="0.00")
    body = create_provider_body(data, **reserved(data))
    assert body["cac:TaxTotal"]["cbc:TaxAmount"]["_text"] == "0.00"
    assert body["cac:InvoiceLine"][0]["cbc:LineExtensionAmount"]["_text"] == "0.03"


@pytest.mark.parametrize("change", [
    lambda data: data.update(document_type="07"),
    lambda data: data.update(document_type="08"),
    lambda data: data.update(environment="production"),
    lambda data: data["issuer"].update(environment="production"),
    lambda data: data.update(currency="USD"),
    lambda data: data.update(total="31.00"),
    lambda data: data.update(taxable_base="25.41"),
    lambda data: data["customer"].update(document_type="RUC", document_number="20100070970", name=None),
    lambda data: data["items"][0].update(product_id=None),
    lambda data: data["items"][0].update(quantity="0"),
    lambda data: data["items"][0].update(quantity=1.0),
    lambda data: data["items"][0].update(total="NaN"),
    lambda data: data["items"][0].update(tax_rate="10.50"),
    lambda data: data["items"][0].update(affectation="20"),
    lambda data: data["items"][0].update(affectation="30"),
    lambda data: data["items"][0].update(net_amount="25.41", tax_amount="4.59"),
    lambda data: data["items"][0].update(discount="1.00"),
    lambda data: data.update(delivery_fee="5.00"),
    lambda data: data.update(items=[]),
])
def test_unsupported_or_inconsistent_snapshots_stay_closed(change):
    data = snapshot()
    identity = reserved(data)
    change(data)
    with pytest.raises(ValueError, match="^CONTRACT_UNVERIFIED$"):
        create_provider_body(data, **identity)


@pytest.mark.parametrize("file_name", [
    "20100070971-03-B001-00000001", "20100070970-01-B001-00000001", "20100070970-03-B002-00000001",
    "20100070970-03-F001-00000001", "20100070970-03-B001-00000000", "20100070970-03-B001-1",
])
def test_reserved_identity_cannot_change_issuer_type_series_or_number(file_name):
    data = snapshot()
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **reserved(data, file_name=file_name))


@pytest.mark.parametrize("kind", ["01", "03", "07", "08"])
def test_document_identifiers_use_ascii_digits_only(kind):
    data = snapshot(kind)
    identity = reserved(data)
    data["issuer"]["ruc"] = "２０１０００７０９７０"
    identity["file_name"] = identity["file_name"].replace("20100070970", data["issuer"]["ruc"])
    if kind in {"07", "08"}:
        data["original_file_name"] = data["original_file_name"].replace("20100070970", data["issuer"]["ruc"])
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **identity)


def test_identified_customer_document_uses_ascii_digits_only():
    data = snapshot()
    data["customer"]["document_number"] = "１２３４５６７８"
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **reserved(data))


@pytest.mark.parametrize("issue", [datetime(2026, 11, 7), datetime(2026, 11, 8, 5, 0, tzinfo=timezone.utc)])
def test_issue_time_requires_explicit_timezone_and_frozen_lima_date(issue):
    data = snapshot()
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **reserved(data, issue))


def test_invoice_requires_ruc_and_preserves_leading_zero_dni():
    data = snapshot()
    body = create_provider_body(data, **reserved(data))
    assert body["cac:AccountingCustomerParty"]["cac:Party"]["cac:PartyIdentification"]["cbc:ID"]["_text"] == "00000000"
    data.update(document_type="01", series="F001")
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **reserved(data))


def test_anonymous_boleta_uses_only_official_generator_placeholders():
    data = snapshot()
    data["customer"] = {"document_type": None, "document_number": None, "name": None, "email": None}
    body = create_provider_body(data, **reserved(data))
    official = json.loads((FIXTURES / "official-03-anonymous.json").read_text(encoding="utf-8-sig"), parse_float=Decimal)
    assert body["cac:AccountingCustomerParty"] == official["cac:AccountingCustomerParty"]
    data.update(document_type="01", series="F001")
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **reserved(data))


def test_dni_boleta_without_name_matches_complete_official_example():
    data = snapshot()
    data["customer"]["name"] = None
    before = deepcopy(data)
    official = json.loads((FIXTURES / "official-03-dni-no-name.json").read_text(encoding="utf-8-sig"), parse_float=Decimal)
    issue = datetime.fromisoformat(f"2026-11-07T{official['cbc:IssueTime']['_text']}-05:00")
    body = create_provider_body(data, **reserved(data, issue))
    official["cac:AccountingSupplierParty"]["cac:Party"]["cac:PartyName"]["cbc:Name"]["_text"] = data["issuer"]["legal_name"]
    assert_official(body, official)
    assert data == before


def test_service_unit_matches_complete_official_example():
    data = snapshot()
    data["customer"]["name"] = None
    data.update(subtotal="0.00", delivery_fee="30.00")
    data["items"][0].update(product_id=None, order_item_id=None)
    before = deepcopy(data)
    official = json.loads((FIXTURES / "official-03-service.json").read_text(encoding="utf-8-sig"), parse_float=Decimal)
    issue = datetime.fromisoformat(f"2026-11-07T{official['cbc:IssueTime']['_text']}-05:00")
    body = create_provider_body(data, **reserved(data, issue))
    official["cac:AccountingSupplierParty"]["cac:Party"]["cac:PartyName"]["cbc:Name"]["_text"] = data["issuer"]["legal_name"]
    assert_official(body, official)
    assert data == before


def test_eligible_reduced_rate_matches_official_shape_with_frozen_amounts():
    data = snapshot()
    data["customer"]["name"] = None
    data["issuer"]["reduced_rate_verified"] = True
    data.update(subtotal="0.00", delivery_fee="28.09", total="28.09", tax_amount="2.67")
    data["items"][0].update(product_id=None, order_item_id=None, gross_amount="28.09", total="28.09",
                          unit_price="28.09", tax_amount="2.67", tax_rate="10.50")
    before = deepcopy(data)
    official = json.loads((FIXTURES / "official-03-rate-10_5.json").read_text(encoding="utf-8-sig"), parse_float=Decimal)
    issue = datetime.fromisoformat(f"2026-11-07T{official['cbc:IssueTime']['_text']}-05:00")
    body = create_provider_body(data, **reserved(data, issue))
    official["cac:AccountingSupplierParty"]["cac:Party"]["cac:PartyName"]["cbc:Name"]["_text"] = data["issuer"]["legal_name"]
    # The generator retained its previous unrounded unit base when the tax
    # selector changed. That value is not in our snapshot. We derive prices
    # from the frozen paid total28.09, preserving its base25.42 and tax2.67;
    # this checks the official structure, not equality with those old prices.
    official["cac:InvoiceLine"][0]["cac:Price"]["cbc:PriceAmount"]["_text"] = Decimal("25.4208144796")
    official["cac:InvoiceLine"][0]["cac:PricingReference"]["cac:AlternativeConditionPrice"]["cbc:PriceAmount"]["_text"] = Decimal("28.09")
    assert_official(body, official)
    assert data == before


@pytest.mark.parametrize(("verified", "year"), [(False, 2026), (None, 2026), ("true", 2026), (True, 2025), (True, 2027)])
def test_reduced_rate_requires_explicit_verified_eligibility_for_2026(verified, year):
    data = snapshot()
    data["issuer"]["reduced_rate_verified"] = verified
    data["items"][0].update(gross_amount="28.09", total="28.09", tax_amount="2.67", tax_rate="10.50")
    data.update(subtotal="28.09", total="28.09", tax_amount="2.67", issued_at=f"{year}-11-07")
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **reserved(data, datetime(year, 11, 7, 21, 0, tzinfo=timezone.utc)))


def test_mixed_rates_remain_closed_until_their_aggregation_contract_is_verified():
    data = snapshot()
    data["issuer"]["reduced_rate_verified"] = True
    data["items"].append(dict(data["items"][0], gross_amount="28.09", total="28.09", unit_price="28.09",
                             tax_amount="2.67", tax_rate="10.50"))
    data.update(subtotal="58.09", total="58.09", taxable_base="50.84", tax_amount="7.25")
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **reserved(data))


@pytest.mark.parametrize("kind", ["01", "03", "07"])
def test_delivery_and_products_have_distinct_units_even_when_text_is_misleading(kind):
    data = snapshot(kind)
    data["items"][0]["description"] = "Servicio de entrega"
    data["items"].append(dict(data["items"][0], product_id=None, order_item_id=None, quantity="1",
                              description="Cualquier texto del concepto", unit_price="5.00", gross_amount="5.00",
                              total="5.00", net_amount="4.24", tax_amount="0.76"))
    data.update(delivery_fee="5.00", total="35.00", taxable_base="29.66", tax_amount="5.34")
    before = deepcopy(data)
    body = create_provider_body(data, **reserved(data))
    key = "cac:CreditNoteLine" if kind == "07" else "cac:InvoiceLine"
    quantity = "cbc:CreditedQuantity" if kind == "07" else "cbc:InvoicedQuantity"
    assert [line[quantity]["_attributes"]["unitCode"] for line in body[key]] == ["NIU", "ZZ"]
    assert body["cac:TaxTotal"]["cbc:TaxAmount"]["_text"] == "5.34"
    assert data == before


@pytest.mark.parametrize("change", [
    lambda data: data["items"][-1].update(quantity="2"),
    lambda data: data["items"][-1].update(order_item_id=2),
    lambda data: data["items"][-1].update(discount="1.00", gross_amount="6.00"),
    lambda data: data.update(delivery_fee="6.00", subtotal="29.00"),
])
def test_unverified_service_identity_or_amount_remains_closed(change):
    data = snapshot()
    data["items"].append(dict(data["items"][0], product_id=None, order_item_id=None, quantity="1",
                              unit_price="5.00", gross_amount="5.00", total="5.00", net_amount="4.24", tax_amount="0.76"))
    data.update(delivery_fee="5.00", total="35.00", taxable_base="29.66", tax_amount="5.34")
    change(data)
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **reserved(data))


def test_delivery_requires_exactly_one_matching_concept():
    data = snapshot()
    delivery = dict(data["items"][0], product_id=None, order_item_id=None, quantity="1", unit_price="5.00",
                    gross_amount="5.00", total="5.00", net_amount="4.24", tax_amount="0.76")
    data["items"].extend([delivery, deepcopy(delivery)])
    data.update(subtotal="35.00", delivery_fee="5.00", total="40.00", taxable_base="33.90", tax_amount="6.10")
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **reserved(data))


def test_dni_boleta_over_700_still_requires_customer_name():
    data = snapshot()
    data["customer"]["name"] = None
    data.update(subtotal="701.00", total="701.00", taxable_base="594.07", tax_amount="106.93")
    data["items"][0].update(gross_amount="701.00", total="701.00", net_amount="594.07", tax_amount="106.93")
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **reserved(data))


@pytest.mark.parametrize("kind", ["01", "03"])
def test_ruc_without_name_remains_closed(kind):
    data = snapshot(kind)
    data["customer"].update(document_type="RUC", document_number="20100070970", name=None)
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **reserved(data))


def test_anonymous_boleta_over_700_stays_closed_even_for_malformed_snapshot():
    data = snapshot()
    data["customer"] = {}
    data.update(subtotal="701.00", total="701.00", taxable_base="594.07", tax_amount="106.93")
    data["items"][0].update(gross_amount="701.00", total="701.00", net_amount="594.07", tax_amount="106.93")
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **reserved(data))


@pytest.mark.parametrize("kind", ["07", "08"])
def test_notes_use_only_official_note_keys_and_reference_the_original(kind):
    data = snapshot(kind)
    body = create_provider_body(data, **reserved(data))
    assert "cbc:InvoiceTypeCode" not in body
    assert "cac:InvoiceLine" not in body
    assert "cac:PaymentTerms" not in body
    assert body["cac:BillingReference"]["cac:InvoiceDocumentReference"] == {
        "cbc:ID": {"_text": "F001-00000001"}, "cbc:DocumentTypeCode": {"_text": "01"}}
    assert body["cac:DiscrepancyResponse"]["cbc:ResponseCode"]["_text"] == data["reason_code"]
    key = "cac:CreditNoteLine" if kind == "07" else "cac:DebitNoteLine"
    quantity = "cbc:CreditedQuantity" if kind == "07" else "cbc:DebitedQuantity"
    assert quantity in body[key][0]
    total = "cac:LegalMonetaryTotal" if kind == "07" else "cac:RequestedMonetaryTotal"
    assert body[total] == {"cbc:PayableAmount": {"_attributes": {"currencyID": "PEN"}, "_text": "30.00"}}


def test_debit_value_adjustment_uses_observed_niu_unit_without_inventing_a_product():
    data = snapshot("08")
    data["items"][0].update(product_id=None, order_item_id=None)
    body = create_provider_body(data, **reserved(data))
    assert body["cac:DebitNoteLine"][0]["cbc:DebitedQuantity"]["_attributes"] == {"unitCode": "NIU"}


@pytest.mark.parametrize("kind", ["07", "08"])
@pytest.mark.parametrize("change", [
    lambda data: data.pop("reason_code"),
    lambda data: data.update(reason_code="99"),
    lambda data: data.update(reason=""),
    lambda data: data.pop("original_document_id"),
    lambda data: data.update(original_file_name="20100070971-01-F001-00000001"),
    lambda data: data.update(original_document_type="03"),
    lambda data: data.update(original_file_name="20100070970-01-F001-00000000"),
    lambda data: data.update(original_file_name="20100070970-01-B001-00000001"),
])
def test_note_requires_verified_reason_and_unambiguous_original(kind, change):
    data = snapshot(kind)
    change(data)
    with pytest.raises(ValueError, match="CONTRACT_UNVERIFIED"):
        create_provider_body(data, **reserved(data))


@pytest.mark.parametrize(("value", "expected"), [
    ("30.00", "TREINTA CON 00/100 SOLES"), ("0.01", "CERO CON 01/100 SOLES"),
    ("121.02", "CIENTO VEINTIUNO CON 02/100 SOLES"),
    ("21000.00", "VEINTIÚN MIL CON 00/100 SOLES"),
    ("31000.00", "TREINTA Y UN MIL CON 00/100 SOLES"),
    ("1000001.99", "UN MILLÓN UNO CON 99/100 SOLES"),
    ("21000000.00", "VEINTIÚN MILLONES CON 00/100 SOLES"),
])
def test_amount_legend_is_decimal_and_deterministic(value, expected):
    assert _legend(Decimal(value)) == expected


def test_worker_passes_reserved_identity_without_mutating_snapshot():
    data = snapshot()
    doc = SimpleNamespace(snapshot=data, environment="development", **reserved(data))
    assert _body(doc) == create_provider_body(data, **reserved(data))
    data["items"][0]["tax_rate"] = "10.50"
    with pytest.raises(ProviderError, match="CONTRACT_UNVERIFIED") as caught:
        _body(doc)
    assert caught.value.not_sent is True
