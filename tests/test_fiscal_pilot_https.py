"""Exercise real TLS only on loopback with an ephemeral test certificate and synthetic data."""
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
import ssl
from threading import Event, Thread

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import httpx
import pytest

from app.fiscal import runner, transport
from app.fiscal.config import FiscalSettings, PILOT_RUC
from app.fiscal.security import ProviderCredentials


FILENAME = f"{PILOT_RUC}-01-F901-00000001"
PERSONA = "synthetic_persona"
SETTINGS = FiscalSettings(enabled=True, production_scope=(1, 1), production_issuance_enabled=True)


@pytest.fixture
def tls_provider(tmp_path, monkeypatch):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "loopback fiscal test")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), False)
            .sign(key, hashes.SHA256()))
    cert_file, key_file = tmp_path / "local.crt", tmp_path / "local.key"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()))
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(cert_file, key_file)
    client_tls = ssl.create_default_context(cafile=str(cert_file))
    real_client = httpx.Client
    monkeypatch.setattr(transport.httpx, "Client", lambda **kwargs: real_client(verify=client_tls, **kwargs))
    requests = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, *args):
            pass

        def respond(self):
            content = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = json.loads(content) if content else {}
            requests.append((self.client_address[1], self.path, self.headers.get("Cookie"), body.get("personaToken")))
            if self.path == "/personas/lastDocument":
                result = {"personaId": PERSONA, "production": True, "type": "01", "serie": "F901",
                          "lastNumber": None, "suggestedNumber": "00000001"}
            elif self.path == "/personas/v1/sendBill":
                if self.server.drop_submission_reply:
                    self.close_connection = True
                    return
                result = {"documentId": "synthetic_doc", "status": "PENDIENTE"}
            else:
                assert self.path == "/documents/synthetic_doc/getById"
                result = {"personaId": PERSONA, "production": True, "fileName": FILENAME, "status": "PENDIENTE"}
            data = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Set-Cookie", "previous_request=must-never-be-sent; Path=/; Secure")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = respond

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.drop_submission_reply = False
        server.socket = server_tls.wrap_socket(server.socket, server_side=True)
        monkeypatch.setattr(transport, "BASE_URL", f"https://127.0.0.1:{server.server_port}")
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield requests, server
        finally:
            server.shutdown()
            thread.join(2)


def test_pilot_reuses_tls_without_reusing_credentials_or_cookies(tls_provider):
    requests, _server = tls_provider
    first = ProviderCredentials(PERSONA, "PRD_synthetic_first_token", "production")
    replacement = ProviderCredentials(PERSONA, "PRD_synthetic_new_token", "production")
    with transport.pilot_http_client() as network:
        assert not network.follow_redirects and network.timeout.connect == 10 and network.timeout.read == 30
        initial = transport.ApiSunatClient(first, settings=SETTINGS, client=network)
        initial.send_bill(FILENAME, {"synthetic": True}, contract_verified=True)
        next_job = transport.ApiSunatClient(replacement, settings=SETTINGS, client=network)
        next_job.get_by_id("synthetic_doc")
        next_job.check_connection("01", "F901")
        assert not network.cookies
    assert network.is_closed
    assert len({port for port, *_ in requests}) == 1
    assert [cookie for _, _, cookie, _ in requests] == [None] * 4
    assert [token for *_, token in requests] == [first.persona_token, first.persona_token, None,
                                                  replacement.persona_token]


def test_closed_connection_after_synthetic_send_is_unknown_and_not_replayed(tls_provider):
    requests, server = tls_provider
    server.drop_submission_reply = True
    credentials = ProviderCredentials(PERSONA, "PRD_synthetic_first_token", "production")
    with transport.pilot_http_client() as network:
        provider = transport.ApiSunatClient(credentials, settings=SETTINGS, client=network)
        with pytest.raises(transport.ProviderError) as lost:
            provider.send_bill(FILENAME, {"synthetic": True}, contract_verified=True)
        assert lost.value.outcome_unknown and not lost.value.retryable
    assert [path for _, path, *_ in requests] == ["/personas/lastDocument", "/personas/v1/sendBill"]


def test_worker_can_recover_client_startup_and_closes_it_on_stop(monkeypatch):
    stop = Event()
    retried, closed, cycles = [], [], []

    @contextmanager
    def first_fails():
        if not retried:
            raise OSError("synthetic TLS initialization failure")
        try:
            yield "synthetic_pool"
        finally:
            closed.append(True)

    def process(*args):
        cycles.append(args[-1])
        stop.set()

    monkeypatch.setattr(stop, "wait", lambda seconds: retried.append(seconds))
    monkeypatch.setattr(runner, "pilot_http_client", first_fails)
    monkeypatch.setattr(runner, "_process_queue", process)
    runner._poll(None, SETTINGS, stop, Event(), artifacts=False, archives_ready=Event())
    assert retried == [10] and cycles == ["synthetic_pool"] and closed == [True]
