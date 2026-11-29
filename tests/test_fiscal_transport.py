"""No real APISUNAT credential, network request, mail, or printing is used here."""
from datetime import datetime, timedelta, timezone
from dataclasses import replace
import json
import uuid
import pytest
import httpx
from sqlalchemy import select
from app.database import SessionLocal
from app.models import Order
from app.fiscal.config import FiscalSettings, retry_delay
from app.fiscal.security import CredentialVault, ProviderCredentials, sanitize
from app.fiscal.transport import ApiSunatClient, MockApiSunatClient, ProviderError
from app.fiscal.artifacts import ArtifactStore, download_provider_artifact, spool_email
from app.fiscal.models import FiscalIssuer, FiscalDocument, FiscalJob, FiscalAttempt, FiscalArtifact, FiscalSeries
from app.fiscal.worker import run_once, claim_job
from app.fiscal.backups import _archive, _unpack, create_backup, restore_backup

PERSONA = "synthetic_persona"
TOKEN = "DEV_synthetic_token_only_123456789"
FILE_NAME = "20123456789-03-B001-00000001"


@pytest.fixture
def fiscal_settings(tmp_path):
    return FiscalSettings(enabled=True, root=tmp_path / "data", key_file=tmp_path / "key")


def client(handler, settings):
    return ApiSunatClient(ProviderCredentials(PERSONA, TOKEN),
        client=httpx.Client(transport=httpx.MockTransport(handler)), settings=settings)


def numbering(production=False):
    return {"personaId": PERSONA, "production": production, "type": "03", "serie": "B001",
            "lastNumber": "00000000", "suggestedNumber": "00000001"}


def test_contract_fields_and_pending_is_not_accepted(fiscal_settings):
    calls = []
    def respond(request):
        calls.append(request)
        body = json.loads(request.content)
        if request.url.path == "/personas/lastDocument":
            assert body == {"personaId": PERSONA, "personaToken": TOKEN, "type": "03", "serie": "B001"}
            return httpx.Response(200, json=numbering())
        assert request.url.path == "/personas/v1/sendBill"
        assert set(body) == {"personaId", "personaToken", "fileName", "documentBody"}
        return httpx.Response(200, json={"status": "PENDIENTE", "documentId": "synthetic_doc_1"})
    result = client(respond, fiscal_settings).send_bill(FILE_NAME, {"official_fixture": "supplied_by_test"}, contract_verified=True)
    assert result.status == "PENDIENTE" and len(calls) == 2


def test_unverified_body_and_production_environment_never_send(fiscal_settings):
    calls = []
    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(200, json=numbering(production=True))
    provider = client(respond, fiscal_settings)
    with pytest.raises(ProviderError, match="CONTRACT_UNVERIFIED"):
        provider.send_bill(FILE_NAME, {"x": 1})
    assert calls == []
    with pytest.raises(ProviderError, match="ENVIRONMENT_NOT_DEVELOPMENT"):
        provider.send_bill(FILE_NAME, {"x": 1}, contract_verified=True)
    assert calls == ["/personas/lastDocument"]
    with pytest.raises(ValueError, match="PRODUCTION_DISABLED"):
        ProviderCredentials(PERSONA, TOKEN, "production")


def test_an_injected_real_http_client_cannot_bypass_network_guard(fiscal_settings):
    with httpx.Client() as real_client:
        provider = ApiSunatClient(ProviderCredentials(PERSONA, TOKEN), client=real_client, settings=fiscal_settings)
        with pytest.raises(ProviderError, match="NETWORK_DISABLED"):
            provider.check_connection("03", "B001")


def test_dev_numbering_accepts_only_observed_explicit_null_and_first_suggestion(fiscal_settings):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={**numbering(), "lastNumber": None})
    result = client(respond, fiscal_settings).check_connection("03", "B001")
    assert result["lastNumber"] is None and result["suggestedNumber"] == "00000001"
    assert result["numbering_state"] == "no_last_number_reported"
    assert len(calls) == 1 and calls[0].url.path == "/personas/lastDocument"
    assert "series_unused" not in result and "reserved" not in result
    normal = client(lambda request: httpx.Response(200, json=numbering()), fiscal_settings).check_connection("03", "B001")
    assert normal["numbering_state"] == "number_reported"


@pytest.mark.parametrize("suggested", ["00000002", "00000000", "1", None, 1])
def test_dev_numbering_null_other_suggestion_remains_invalid(fiscal_settings, suggested):
    provider = client(lambda request: httpx.Response(200, json={**numbering(), "lastNumber": None,
        "suggestedNumber": suggested}), fiscal_settings)
    with pytest.raises(ProviderError, match="INVALID_NUMBERING_RESPONSE"):
        provider.check_connection("03", "B001")


def test_dev_numbering_missing_last_number_is_not_null_compatibility(fiscal_settings):
    payload = numbering()
    del payload["lastNumber"]
    with pytest.raises(ProviderError, match="INVALID_NUMBERING_RESPONSE"):
        client(lambda request: httpx.Response(200, json=payload), fiscal_settings).check_connection("03", "B001")


@pytest.mark.parametrize("last_number,suggested_number,requested_number", [
    ("00000001", "00000002", 1),
    ("00000005", "00000006", 4),
    ("00000000", "00000003", 2),
])
def test_send_blocks_number_collision_or_rollback_before_bill_post(
        fiscal_settings, last_number, suggested_number, requested_number):
    paths = []
    def respond(request):
        paths.append(request.url.path)
        assert request.url.path == "/personas/lastDocument"
        return httpx.Response(200, json={**numbering(), "lastNumber": last_number,
                                        "suggestedNumber": suggested_number})
    file_name = f"20123456789-03-B001-{requested_number:08d}"
    with pytest.raises(ProviderError) as result:
        client(respond, fiscal_settings).send_bill(file_name, {"x": 1}, contract_verified=True)
    error = result.value
    assert error.code == "PROVIDER_NUMBERING_CONFLICT"
    assert error.not_sent and not error.retryable and not error.outcome_unknown
    assert paths == ["/personas/lastDocument"]


@pytest.mark.parametrize("last_number,suggested_number,requested_number", [
    (None, "00000001", 1),
    ("00000000", "00000001", 1),
    ("00000004", "00000005", 5),
    ("00000004", "00000005", 7),
    (None, "00000001", 3),
])
def test_send_preserves_reserved_local_number_including_gaps(
        fiscal_settings, last_number, suggested_number, requested_number):
    paths = []
    file_name = f"20123456789-03-B001-{requested_number:08d}"
    def respond(request):
        paths.append(request.url.path)
        if request.url.path == "/personas/lastDocument":
            return httpx.Response(200, json={**numbering(), "lastNumber": last_number,
                                            "suggestedNumber": suggested_number})
        assert request.url.path == "/personas/v1/sendBill"
        assert json.loads(request.content)["fileName"] == file_name
        return httpx.Response(200, json={"status": "PENDIENTE", "documentId": "synthetic_doc_1"})
    result = client(respond, fiscal_settings).send_bill(file_name, {"x": 1}, contract_verified=True)
    assert result.document_id == "synthetic_doc_1"
    assert paths == ["/personas/lastDocument", "/personas/v1/sendBill"]


def test_zero_number_never_queries_or_submits(fiscal_settings):
    def respond(request):
        pytest.fail("An invalid zero number must not contact the provider")
    with pytest.raises(ProviderError, match="INVALID_BILL_REQUEST") as result:
        client(respond, fiscal_settings).send_bill("20123456789-03-B001-00000000", {"x": 1}, contract_verified=True)
    assert result.value.not_sent and not result.value.outcome_unknown


def test_numbering_is_checked_again_on_an_explicit_retry(fiscal_settings):
    paths = []
    def respond(request):
        paths.append(request.url.path)
        if request.url.path == "/personas/lastDocument":
            used = len(paths) > 1
            return httpx.Response(200, json={**numbering(),
                "lastNumber": "00000001" if used else "00000000",
                "suggestedNumber": "00000002" if used else "00000001"})
        raise httpx.ConnectError("synthetic connection failure")
    provider = client(respond, fiscal_settings)
    with pytest.raises(ProviderError, match="CONNECTION_FAILED") as initial:
        provider.send_bill(FILE_NAME, {"x": 1}, contract_verified=True)
    assert initial.value.not_sent
    with pytest.raises(ProviderError, match="PROVIDER_NUMBERING_CONFLICT") as retry:
        provider.send_bill(FILE_NAME, {"x": 1}, contract_verified=True)
    assert retry.value.not_sent and not retry.value.retryable
    assert paths == ["/personas/lastDocument", "/personas/v1/sendBill", "/personas/lastDocument"]


@pytest.mark.parametrize("field,value", [("production", True), ("personaId", "another_persona"),
    ("type", "01"), ("serie", "B002")])
def test_dev_empty_numbering_does_not_weaken_environment_or_identity_guards(fiscal_settings, field, value):
    payload = {**numbering(), "lastNumber": None, field: value}
    with pytest.raises(ProviderError):
        client(lambda request: httpx.Response(200, json=payload), fiscal_settings).check_connection("03", "B001")


def test_dev_cli_invalid_arguments_do_not_echo_secret(monkeypatch, capsys):
    import scripts.fiscal_credentials as command
    monkeypatch.setattr("sys.argv", ["fiscal_credentials.py", "status", "--business-id", "6", "--branch-id", "6", "--token", TOKEN])
    with pytest.raises(SystemExit) as result:
        command.main()
    output = capsys.readouterr()
    assert result.value.code == 2 and TOKEN not in output.out and TOKEN not in output.err


def test_dev_cli_does_not_use_getpass_fallback(fiscal_settings, monkeypatch, capsys):
    import scripts.fiscal_credentials as command
    import warnings
    from getpass import GetPassWarning
    monkeypatch.setattr(command.FiscalSettings, "from_env", lambda: fiscal_settings)
    monkeypatch.setattr("sys.argv", ["fiscal_credentials.py", "set", "--business-id", "6", "--branch-id", "6"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: PERSONA)
    def failed_getpass(prompt):
        warnings.warn("Cannot control echo", GetPassWarning)
        pytest.fail("Must abort before fallback reading")
    monkeypatch.setattr(command, "getpass", failed_getpass)
    assert command.main() == 1
    output = capsys.readouterr()
    assert "INTERACTIVE_SECRET_INPUT_REQUIRED" in output.out and TOKEN not in output.out and TOKEN not in output.err


def test_dev_cli_requires_terminal_and_retains_prd_rejection(fiscal_settings, monkeypatch, capsys):
    import scripts.fiscal_credentials as command
    monkeypatch.setattr(command.FiscalSettings, "from_env", lambda: fiscal_settings)
    monkeypatch.setattr("sys.argv", ["fiscal_credentials.py", "set", "--business-id", "6", "--branch-id", "6"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert command.main() == 1
    assert "INTERACTIVE_SECRET_INPUT_REQUIRED" in capsys.readouterr().out
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: PERSONA)
    monkeypatch.setattr(command, "getpass", lambda prompt: "PRD_synthetic_never_real_12345")
    assert command.main() == 1
    output = capsys.readouterr()
    assert "FISCAL_PRODUCTION_DISABLED" in output.out and "PRD_synthetic" not in output.out
    assert not (fiscal_settings.root / "credentials").exists()


def test_enabled_local_module_rejects_a_remote_or_unrelated_database(monkeypatch):
    monkeypatch.setenv("FISCAL_LOCAL_ENABLED", "true")
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("DATABASE_URL", "postgresql://synthetic:secret@remote.example/escalar_fiscal_local")
    with pytest.raises(ValueError, match="ISOLATED_DATABASE") as result:
        FiscalSettings.from_env()
    assert "secret" not in str(result.value)
    monkeypatch.setenv("DATABASE_URL", "postgresql://synthetic:secret@127.0.0.1/production")
    with pytest.raises(ValueError, match="ISOLATED_DATABASE"):
        FiscalSettings.from_env()
    monkeypatch.setenv("DATABASE_URL", "postgresql://synthetic:secret@127.0.0.1/escalar_fiscal_local")
    assert FiscalSettings.from_env().enabled


def test_exact_isolated_postgres_test_tuple_is_supported(monkeypatch):
    monkeypatch.setenv("FISCAL_LOCAL_ENABLED", "true")
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("API_TOOLS_LOCAL_PG_TEST", "true")
    monkeypatch.setenv("DATABASE_URL", "postgresql://api_tools_test:synthetic@127.0.0.1/escalar_agent_isolated")
    assert FiscalSettings.from_env().enabled


def test_disabled_feature_does_not_change_existing_remote_configuration(monkeypatch):
    monkeypatch.setenv("FISCAL_LOCAL_ENABLED", "false")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("DATABASE_URL", "postgresql://synthetic:secret@remote.example/production")
    assert not FiscalSettings.from_env().enabled


@pytest.mark.parametrize("failure,code,unknown,retryable", [
    (httpx.ReadTimeout("contains secret URL"), "REQUEST_TIMEOUT", True, False),
    (httpx.WriteError("contains secret URL"), "TRANSPORT_FAILED", True, False),
    (httpx.ConnectError("contains secret URL"), "CONNECTION_FAILED", False, True),
    (502, "PROVIDER_UNAVAILABLE", True, False),
    (429, "PROVIDER_RATE_LIMIT", True, False),
    (401, "AUTHENTICATION_FAILED", False, False),
])
def test_send_failures_are_classified_without_hidden_retries(fiscal_settings, failure, code, unknown, retryable):
    paths = []
    def respond(request):
        paths.append(request.url.path)
        if request.url.path.endswith("lastDocument"):
            return httpx.Response(200, json=numbering())
        if isinstance(failure, Exception):
            raise failure
        return httpx.Response(failure)
    with pytest.raises(ProviderError) as result:
        client(respond, fiscal_settings).send_bill(FILE_NAME, {"x": 1}, contract_verified=True)
    error = result.value
    assert (error.code, error.outcome_unknown, error.retryable) == (code, unknown, retryable)
    assert len(paths) == 2 and TOKEN not in str(error) and "secret URL" not in str(error)


def test_get_all_uses_exact_documented_filter_without_inventing_id(fiscal_settings):
    def respond(request):
        assert request.url.path == "/documents/getAll"
        assert dict(request.url.params) == {"personaId": PERSONA, "personaToken": TOKEN, "type": "03",
            "serie": "B001", "number": "00000001", "limit": "100", "skip": "0"}
        return httpx.Response(200, json=[{"personaId": PERSONA, "production": False,
            "status": "ACEPTADO", "fileName": FILE_NAME, "faults": [], "notes": []}])
    result = client(respond, fiscal_settings).find_documents("03", "B001", 1)
    assert "documentId" not in result[0]


@pytest.mark.parametrize("format", ["A4", "A5", "ticket58mm", "ticket80mm"])
def test_pdf_formats_and_document_query(fiscal_settings, format):
    def respond(request):
        assert request.url.path == f"/documents/synthetic_doc_1/getPDF/{format}/{FILE_NAME}.pdf"
        return httpx.Response(200, content=b"%PDF-1.4\nsynthetic")
    assert client(respond, fiscal_settings).get_pdf("synthetic_doc_1", format, FILE_NAME).startswith(b"%PDF-")


@pytest.mark.parametrize("format", ["A4", "A5", "ticket58mm", "ticket80mm"])
def test_pdf_follows_one_exact_verified_provider_redirect_without_credentials(fiscal_settings, format):
    calls = []
    target_format = {"ticket58mm": "58mm", "ticket80mm": "80mm"}.get(format, format)
    destination = f"https://pdf.apisunat.com/synthetic_doc_1/{target_format}/{FILE_NAME}.PDF"
    def respond(request):
        calls.append(request)
        assert not request.url.query and not request.content and "authorization" not in request.headers
        if len(calls) == 1:
            return httpx.Response(301, headers={"Location": destination})
        assert str(request.url) == destination
        return httpx.Response(200, content=b"%PDF-1.4\nsynthetic")
    assert client(respond, fiscal_settings).get_pdf("synthetic_doc_1", format, FILE_NAME).startswith(b"%PDF-")
    assert len(calls) == 2


@pytest.mark.parametrize("destination", [
    "http://pdf.apisunat.com/synthetic_doc_1/A4/{name}.PDF",
    "https://untrusted.invalid/synthetic_doc_1/A4/{name}.PDF",
    "https://pdf.apisunat.com/another_document/A4/{name}.PDF",
    "https://pdf.apisunat.com/synthetic_doc_1/A4/{name}.PDF?token=unexpected",
    "https://user@pdf.apisunat.com/synthetic_doc_1/A4/{name}.PDF",
    "https://pdf.apisunat.com/synthetic_doc_1/A5/{name}.PDF",
])
def test_pdf_redirect_rejects_changed_origin_identity_format_and_query(fiscal_settings, destination):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(301, headers={"Location": destination.format(name=FILE_NAME)})
    with pytest.raises(ProviderError, match="PROVIDER_REDIRECT_NOT_ALLOWED"):
        client(respond, fiscal_settings).get_pdf("synthetic_doc_1", "A4", FILE_NAME)
    assert len(calls) == 1


def test_malformed_pdf_redirect_is_blocked_by_http_client_without_retry(fiscal_settings):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(301, headers={"Location": f"https://pdf.apisunat.com:bad/synthetic_doc_1/A4/{FILE_NAME}.PDF"})
    with pytest.raises(ProviderError, match="PROVIDER_PROTOCOL_ERROR") as error:
        client(respond, fiscal_settings).get_pdf("synthetic_doc_1", "A4", FILE_NAME)
    assert len(calls) == 1 and not error.value.retryable


def test_pdf_redirect_chain_does_not_loop(fiscal_settings):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(301, headers={"Location": f"https://pdf.apisunat.com/synthetic_doc_1/A4/{FILE_NAME}.PDF"})
    with pytest.raises(ProviderError, match="PROVIDER_REQUEST_REJECTED"):
        client(respond, fiscal_settings).get_pdf("synthetic_doc_1", "A4", FILE_NAME)
    assert len(calls) == 2


@pytest.mark.parametrize("format,width,height", [("A4", 595, 842), ("A5", 420, 595), ("ticket58mm", 164, 800), ("ticket80mm", 227, 800)])
def test_mock_pdf_real_paper_sizes_sale_content_and_escaped_unicode(format, width, height):
    snapshot = {"document_type": "03", "issuer": {"legal_name": "Restaurante sintético", "ruc": "20123456789"},
        "customer": {"name": "María (cliente)", "document_type": "DNI", "document_number": "00123456"},
        "items": [{"quantity": "1", "description": "Pizza \"Hawaiana\"", "total": "30.00"}],
        "total": "30.00", "currency": "PEN", "tax_amount": "4.58", "taxable_base": "25.42"}
    content = MockApiSunatClient(snapshot).get_pdf("synthetic_doc_1", format, FILE_NAME)
    assert f"/MediaBox [0 0 {width} {height}]".encode() in content
    assert b"SIN VALOR TRIBUTARIO" in content and b"Hawaiana" in content and b"30.00" in content
    assert b"00123456" in content and b"\\355" in content and b"\\050cliente\\051" in content


def test_identity_and_error_redaction(fiscal_settings):
    def respond(request):
        return httpx.Response(200, json={"personaId": "another_business", "production": False,
            "status": "ACEPTADO", "fileName": FILE_NAME})
    with pytest.raises(ProviderError, match="IDENTITY_MISMATCH"):
        client(respond, fiscal_settings).get_by_id("synthetic_doc_1")
    value = sanitize({"personaToken": TOKEN, "message": f"https://x.test/?personaToken={TOKEN}&a=1", "nested": [TOKEN]}, [TOKEN])
    assert TOKEN not in json.dumps(value)


def test_vault_encryption_scope_replacement_and_external_key(fiscal_settings):
    vault = CredentialVault(fiscal_settings.root, fiscal_settings.key_file)
    vault.save(1, 1, ProviderCredentials(PERSONA, TOKEN))
    encrypted = next((fiscal_settings.root / "credentials").glob("*.enc")).read_bytes()
    assert TOKEN.encode() not in encrypted
    assert vault.load(1, 1).persona_token == TOKEN and TOKEN not in repr(vault.load(1, 1))
    with pytest.raises(ValueError, match="UNAVAILABLE"):
        vault.load(1, 2)
    vault.save(1, 1, ProviderCredentials(PERSONA, "DEV_another_synthetic_token_123"))
    assert vault.load(1, 1).persona_token != TOKEN
    assert vault.metadata(1, 1) == {"configured": True, "environment": "development"}
    with pytest.raises(ValueError, match="KEY_INSIDE"):
        CredentialVault(fiscal_settings.root, fiscal_settings.root / "key")


def test_artifacts_hash_traversal_host_and_mail_are_local(fiscal_settings):
    store = ArtifactStore(fiscal_settings.root)
    values = store.put(1, 1, "document_123", "pdf", b"%PDF-synthetic", "A4")
    assert store.read(values["storage_path"], values["sha256"]) == b"%PDF-synthetic"
    assert store.put(1, 1, "document_123", "pdf", b"%PDF-synthetic", "A4") == values
    with pytest.raises(ValueError, match="PATH"):
        store.read("../secret", values["sha256"])
    with pytest.raises(ProviderError, match="HOST_NOT_ALLOWED"):
        download_provider_artifact("http://127.0.0.1/secret", allowed_hosts={"apisunat.com"})
    args = dict(business_id=1, branch_id=1, document_id="document_123", email="synthetic@example.invalid",
                idempotency_key="test", pdf=b"%PDF-synthetic")
    assert spool_email(fiscal_settings.root, **args) == spool_email(fiscal_settings.root, **args)
    assert len(list((fiscal_settings.root / "mail-spool").rglob("*.eml"))) == 1


@pytest.fixture
def document(tenant):
    with SessionLocal.begin() as db:
        order = Order(business_id=tenant["business_id"], branch_id=tenant["branch_id"],
                      number="FISCAL-SYNTHETIC", channel="pickup", status="delivered", total="20")
        db.add(order)
        db.flush()
        issuer = FiscalIssuer(business_id=tenant["business_id"], branch_id=tenant["branch_id"],
            environment="mock", ruc="20123456789", legal_name="Synthetic SAC", address="Test street",
            ubigeo="150101", tax_regime="GENERAL", verification_note="Synthetic only", verified_at=datetime.now(timezone.utc))
        db.add(issuer)
        db.flush()
        row = FiscalDocument(id=str(uuid.uuid4()), business_id=tenant["business_id"], branch_id=tenant["branch_id"],
            issuer_id=issuer.id, order_id=order.id, environment="mock", ruc=issuer.ruc, document_type="03",
            series="B001", number=1, file_name=FILE_NAME, snapshot={}, preview_hash="a"*64,
            request_fingerprint="b"*64, idempotency_key="synthetic_unique", created_by="test")
        db.add(row)
        db.flush()
        db.add(FiscalJob(document_id=row.id))
        return row.id


def test_mock_durable_lifecycle_artifacts_and_no_second_send(document, fiscal_settings):
    assert run_once(SessionLocal, settings=fiscal_settings)  # received, not accepted
    with SessionLocal() as db:
        row = db.get(FiscalDocument, document)
        assert row.local_status == "pending" and row.provider_document_id.startswith("mock_")
    assert run_once(SessionLocal, settings=fiscal_settings)  # acceptance
    assert run_once(SessionLocal, settings=fiscal_settings)  # files
    assert not run_once(SessionLocal, settings=fiscal_settings)
    with SessionLocal() as db:
        assert db.get(FiscalDocument, document).local_status == "accepted"
        assert len(db.scalars(select(FiscalArtifact).where(FiscalArtifact.document_id == document)).all()) == 6
        assert len(db.scalars(select(FiscalAttempt).where(FiscalAttempt.kind == "send")).all()) == 1


def test_number_conflict_keeps_local_reservation_for_review_without_resend(document, fiscal_settings):
    paths = []
    def respond(request):
        paths.append(request.url.path)
        assert request.url.path == "/personas/lastDocument"
        return httpx.Response(200, json={**numbering(), "lastNumber": "00000001",
                                        "suggestedNumber": "00000002"})
    transport = client(respond, fiscal_settings)
    class ConflictProvider(MockApiSunatClient):
        def send_bill(self, file_name, body, **kwargs):
            return transport.send_bill(file_name, body, contract_verified=True)
    with SessionLocal.begin() as db:
        row = db.get(FiscalDocument, document)
        db.add(FiscalSeries(issuer_id=row.issuer_id, environment=row.environment, ruc=row.ruc,
                           document_type=row.document_type, series=row.series, last_number=row.number))
    factory = lambda doc: ConflictProvider(doc.snapshot, doc.file_name)
    assert run_once(SessionLocal, provider_factory=factory, settings=fiscal_settings)
    assert not run_once(SessionLocal, provider_factory=factory, settings=fiscal_settings)
    assert paths == ["/personas/lastDocument"]
    with SessionLocal() as db:
        row = db.get(FiscalDocument, document)
        assert row.local_status == "manual_review" and row.number == 1 and row.file_name == FILE_NAME
        assert row.provider_document_id is None and db.scalar(select(FiscalSeries.last_number)) == 1
        job = db.scalar(select(FiscalJob))
        assert job.status == "manual_review" and job.last_error_code == "PROVIDER_NUMBERING_CONFLICT"
        attempts = list(db.scalars(select(FiscalAttempt)))
        assert len(attempts) == 1 and attempts[0].error_code == "PROVIDER_NUMBERING_CONFLICT"


def test_unknown_send_is_never_resent_and_empty_query_is_not_absence(document, fiscal_settings):
    class Timeout(MockApiSunatClient):
        def send_bill(self, *args, **kwargs):
            raise ProviderError("REQUEST_TIMEOUT", outcome_unknown=True)
    factory = lambda doc: Timeout(doc.snapshot, doc.file_name)
    assert run_once(SessionLocal, provider_factory=factory, settings=fiscal_settings)
    assert run_once(SessionLocal, provider_factory=factory, settings=fiscal_settings)
    assert not run_once(SessionLocal, provider_factory=factory, settings=fiscal_settings)
    with SessionLocal() as db:
        job = db.scalar(select(FiscalJob))
        assert job.kind == "reconcile" and job.status == "manual_review"
        assert db.get(FiscalDocument, document).local_status == "unknown"
        assert len(db.scalars(select(FiscalAttempt).where(FiscalAttempt.kind == "send")).all()) == 1


def test_only_provable_prewrite_failure_retries_with_independent_attempts(document, fiscal_settings):
    settings = replace(fiscal_settings, max_attempts=2)
    class ConnectionFailure(MockApiSunatClient):
        def send_bill(self, *args, **kwargs):
            raise ProviderError("CONNECTION_FAILED", retryable=True, not_sent=True)
    factory = lambda doc: ConnectionFailure(doc.snapshot, doc.file_name)
    assert run_once(SessionLocal, provider_factory=factory, settings=settings)
    with SessionLocal.begin() as db:
        row = db.scalar(select(FiscalJob))
        assert row.status == "queued" and row.attempts == 1
        row.available_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert run_once(SessionLocal, provider_factory=factory, settings=settings)
    assert not run_once(SessionLocal, provider_factory=factory, settings=settings)
    with SessionLocal() as db:
        assert db.scalar(select(FiscalJob)).status == "manual_review"
        attempts = db.scalars(select(FiscalAttempt).where(FiscalAttempt.kind == "send")).all()
        assert len(attempts) == 2 and all(item.error_code == "CONNECTION_FAILED" for item in attempts)
        assert all("documentBody" in item.request and TOKEN not in json.dumps(item.request) for item in attempts)


def test_pending_polling_is_bounded_and_does_not_repeat_send(document, fiscal_settings):
    settings = replace(fiscal_settings, max_attempts=2)
    factory = lambda doc: MockApiSunatClient(doc.snapshot, doc.file_name, outcome="PENDIENTE")
    run_once(SessionLocal, provider_factory=factory, settings=settings)
    run_once(SessionLocal, provider_factory=factory, settings=settings)
    with SessionLocal.begin() as db:
        db.scalar(select(FiscalJob)).available_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    run_once(SessionLocal, provider_factory=factory, settings=settings)
    assert not run_once(SessionLocal, provider_factory=factory, settings=settings)
    with SessionLocal() as db:
        assert db.get(FiscalDocument, document).local_status == "pending"
        assert db.scalar(select(FiscalJob)).status == "manual_review"
        assert len(db.scalars(select(FiscalAttempt).where(FiscalAttempt.kind == "send")).all()) == 1


def test_expired_send_lease_after_restart_only_reconciles(document, fiscal_settings):
    claim = claim_job(SessionLocal, fiscal_settings)
    with SessionLocal.begin() as db:
        db.get(FiscalJob, claim[0]).lease_until = datetime.now(timezone.utc) - timedelta(seconds=10)
    assert run_once(SessionLocal, settings=fiscal_settings)
    with SessionLocal() as db:
        assert db.get(FiscalDocument, document).local_status == "unknown"
        attempt = db.get(FiscalAttempt, claim[3])
        assert attempt.outcome == "unknown" and attempt.finished_at is not None
        assert db.scalar(select(FiscalJob)).status == "manual_review"


@pytest.mark.parametrize("outcome,expected", [("RECHAZADO", "rejected"), ("EXCEPCION", "exception")])
def test_terminal_state_never_resends_and_preserves_rejection_evidence(document, fiscal_settings, outcome, expected):
    factory = lambda doc: MockApiSunatClient(doc.snapshot, doc.file_name, outcome=outcome)
    run_once(SessionLocal, provider_factory=factory, settings=fiscal_settings)
    run_once(SessionLocal, provider_factory=factory, settings=fiscal_settings)
    if outcome == "RECHAZADO":
        assert run_once(SessionLocal, provider_factory=factory, settings=fiscal_settings)
    assert not run_once(SessionLocal, provider_factory=factory, settings=fiscal_settings)
    with SessionLocal() as db:
        assert db.get(FiscalDocument, document).local_status == expected
        assert set(db.scalars(select(FiscalArtifact.kind))) == ({"xml", "cdr"} if outcome == "RECHAZADO" else set())


def test_restore_marker_pauses_worker(document, fiscal_settings):
    fiscal_settings.root.mkdir(parents=True)
    (fiscal_settings.root / "RESTORE_RECONCILIATION_REQUIRED").write_text("paused")
    assert not run_once(SessionLocal, settings=fiscal_settings)
    with SessionLocal() as db:
        assert db.get(FiscalDocument, document).local_status == "queued"


def test_backup_encrypted_and_restore_requires_empty_local_db(fiscal_settings, tmp_path, monkeypatch):
    import app.fiscal.backups as module
    fake_database = "postgresql://synthetic:synthetic@127.0.0.1:5432/escalar_fiscal_test"
    monkeypatch.setattr(module.shutil, "which", lambda name: name)
    seen = []
    def fake_run(command, env, data=None):
        seen.append((command[0], data))
        if command[0] == "pg_dump": return b"synthetic-postgres-dump"
        if command[0] == "psql": return b"0\n"
        return b""
    monkeypatch.setattr(module, "_run", fake_run)
    store = ArtifactStore(fiscal_settings.root)
    store.put(1, 1, "document_123", "pdf", b"%PDF-synthetic", "A4")
    path = tmp_path / "backup.enc"
    result = create_backup(fake_database, fiscal_settings, path)
    assert result["encrypted"] and b"synthetic-postgres-dump" not in path.read_bytes()
    restored = tmp_path / "restored"
    result = restore_backup(path, fake_database, fiscal_settings, restored)
    assert result["worker_paused"] and (restored / "RESTORE_RECONCILIATION_REQUIRED").exists()
    assert len(list((restored / "artifacts").rglob("pdf-*"))) == 1
    assert seen[-1] == ("pg_restore", b"synthetic-postgres-dump")
    with pytest.raises(ValueError, match="LOOPBACK"):
        create_backup("postgresql://x:x@production.example/escalar_fiscal_test", fiscal_settings, tmp_path / "forbidden")
    with pytest.raises(ValueError, match="NEW_DIRECTORY"):
        restore_backup(path, fake_database, fiscal_settings, restored)


def test_backup_rejects_path_traversal_and_backoff_is_bounded():
    assert _unpack(_archive({"database.dump": b"test"}))["database.dump"] == b"test"
    with pytest.raises(ValueError, match="INVALID_ARCHIVE"):
        _unpack(_archive({"database.dump": b"test", "../escape": b"bad"}))
    assert 0 <= retry_delay(50, random_value=1) <= 300
