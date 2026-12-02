"""Committed work, pacing and independence of the pilot's receipt and archive workers."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from threading import Event

import httpx
import pytest
from sqlalchemy import event, func, select

from app.database import SessionLocal, engine
from app.fiscal import api, runner, worker
from app.fiscal.models import FiscalDocument, FiscalJob
from app.fiscal.schemas import DocumentInput
from app.fiscal.security import production_credentials
from app.fiscal.transport import ApiSunatClient, BillSubmission, ProviderError
from test_fiscal_core import actor, add_sale, preview_request, reserve
from test_fiscal_pilot import pilot
from test_fiscal_transport import client, fiscal_settings

BUYER = {"document_type": "RUC", "document_number": "20100070970", "name": "Cliente de prueba SAC"}


def invoice_intent(db, actor, sale):
    request = preview_request(sale, document_type="01", customer=BUYER)
    preview = api.preview(request, actor, db)
    return DocumentInput.model_validate(request.model_dump() | {"preview_hash": preview["preview_hash"]})


def test_endpoint_wakes_after_successful_commit_only(pilot, actor, monkeypatch):
    observations = []

    def wake():
        with SessionLocal() as reader:
            observations.append(reader.scalar(select(func.count(FiscalJob.id))))

    monkeypatch.setattr(api, "wake_pilot_worker", wake)
    with SessionLocal() as db:
        intent = invoice_intent(db, actor, pilot[1])
        assert observations == []

        def fail_commit(session):
            raise RuntimeError("injected commit failure")

        event.listen(db, "before_commit", fail_commit, once=True)
        with pytest.raises(RuntimeError, match="injected commit failure"):
            api.create(intent, "wake-reservation", actor, db)
        db.rollback()
        assert observations == []
        assert db.scalar(select(func.count(FiscalJob.id))) == 0
        first = api.create(intent, "wake-reservation", actor, db)
        assert observations == [1]
        replay = api.create(intent, "wake-reservation", actor, db)
        assert first["id"] == replay["id"]
        assert set(observations) == {1}


@pytest.mark.parametrize("accept_at", [15, sum(worker._PILOT_PENDING_DELAYS) + 300, None])
def test_pilot_checks_at_persisted_deadline_then_backs_off_without_resending(
        pilot, actor, monkeypatch, accept_at):
    settings, sale, _ = pilot
    with SessionLocal.begin() as db:
        document, _ = reserve(db, actor, sale, document_type="01", customer=BUYER)
        document_id, filename = document.id, document.file_name
    start = datetime.now(timezone.utc) + timedelta(seconds=1)
    elapsed = 0.0
    monkeypatch.setattr(worker, "_now", lambda: start + timedelta(seconds=elapsed))
    sent, polls, archive_notifications = [], [], []

    class Provider:
        def send_bill(self, name, body, **kwargs):
            sent.append(name)
            return BillSubmission("synthetic_document", "PENDIENTE")

        def get_by_id(self, _document_id):
            polls.append(elapsed)
            status = "ACEPTADO" if accept_at is not None and elapsed >= accept_at else "PENDIENTE"
            return {"status": status, "fileName": filename}

    def archives_ready():
        with SessionLocal() as db:
            archive_notifications.append(db.scalar(select(FiscalJob.kind)))

    def cycle(next_due=None):
        return worker.run_once(SessionLocal, lambda document: Provider(), settings,
                               artifacts_only=False, on_next_due=next_due, on_artifacts_queued=archives_ready)

    assert cycle()  # committed send
    if accept_at is not None and accept_at > 20:
        with SessionLocal.begin() as db:
            # A recovery read with a known provider ID resumes the same status polling.
            db.scalar(select(FiscalJob)).kind = "reconcile"
    assert cycle()  # immediately check the returned documentId
    for delay in (*worker._PILOT_PENDING_DELAYS, 300):
        due = []
        assert not cycle(due.append)
        assert due == [delay]
        elapsed += delay
        assert cycle()
        if accept_at is not None and elapsed >= accept_at:
            break
    assert sent == [filename]
    assert polls[:16] == list(range(16))
    assert not cycle()
    with SessionLocal() as db:
        job = db.scalar(select(FiscalJob))
        if accept_at is not None:
            assert archive_notifications == ["artifacts"]
            assert db.get(FiscalDocument, document_id).local_status == "accepted"
        else:
            assert elapsed > 1200 and polls[-1] - polls[-2] == 300
            assert job.kind == "poll" and job.status == "queued"
            assert db.get(FiscalDocument, document_id).local_status == "pending"


@pytest.mark.parametrize("header", ["18", "date", None])
def test_rate_limit_respects_retry_after_on_status_reads(fiscal_settings, header):
    now = datetime.now(timezone.utc)
    target = (now + timedelta(seconds=40)).replace(microsecond=0)
    value = format_datetime(target, usegmt=True) if header == "date" else header
    provider = client(lambda _: httpx.Response(429, headers={"Retry-After": value} if value else {}),
                      fiscal_settings)
    with pytest.raises(ProviderError, match="PROVIDER_RATE_LIMIT") as caught:
        provider.get_by_id("synthetic_doc")
    assert caught.value.retryable and not caught.value.outcome_unknown
    assert caught.value.retry_at >= (target if header == "date" else now + timedelta(seconds=int(header or 5)))


@pytest.mark.parametrize("throttled", ["/personas/lastDocument", "/personas/v1/sendBill"])
def test_throttled_preflight_can_retry_but_throttled_submission_only_reconciles(pilot, actor, throttled):
    settings, sale, _ = pilot
    with SessionLocal.begin() as db:
        reserve(db, actor, sale, document_type="01", customer=BUYER)
    requests = []

    def respond(request):
        path = request.url.path
        requests.append(path)
        if path == throttled and requests.count(path) == 1:
            return httpx.Response(429, headers={"Retry-After": "90"})
        if path == "/personas/lastDocument":
            return httpx.Response(200, json={"personaId": "persona_synthetic", "production": True,
                "type": "01", "serie": "F001", "lastNumber": None, "suggestedNumber": "00000001"})
        if path == "/personas/v1/sendBill":
            return httpx.Response(200, json={"status": "PENDIENTE", "documentId": "synthetic_id"})
        assert path == "/documents/getAll"
        return httpx.Response(200, json=[])

    with httpx.Client(transport=httpx.MockTransport(respond)) as network:
        provider = ApiSunatClient(production_credentials("persona_synthetic"), settings=settings, client=network)
        assert worker.run_once(SessionLocal, lambda _: provider, settings)
        delays = []
        assert not worker.run_once(SessionLocal, lambda _: provider, settings, on_next_due=delays.append)
        assert len(delays) == 1 and 85 < delays[0] <= 90
        with SessionLocal.begin() as db:
            job = db.scalar(select(FiscalJob))
            assert job.kind == ("send" if throttled.endswith("lastDocument") else "reconcile")
            assert job.status == "queued"
            job.available_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        assert worker.run_once(SessionLocal, lambda _: provider, settings)
        assert requests.count("/personas/v1/sendBill") == 1
        assert requests[-1] == ("/personas/v1/sendBill" if throttled.endswith("lastDocument") else "/documents/getAll")


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="Uses genuinely independent connections")
def test_idle_sender_handles_next_order_while_first_archive_is_blocked(pilot, actor, tenant, monkeypatch):
    settings, first_sale, _ = pilot
    with SessionLocal.begin() as db:
        first, _ = reserve(db, actor, first_sale, document_type="01", customer=BUYER)
        first_name = first.file_name
        next_sale = add_sale(db, tenant, number="SYN-2").id
    sent = []
    sales_idle, archive_started, release_archive, second_sent = Event(), Event(), Event(), Event()

    class Provider:
        def __init__(self, document):
            self.filename = document.file_name

        def send_bill(self, name, body, **kwargs):
            sent.append(name)
            if name != first_name:
                second_sent.set()
            return BillSubmission("synthetic_document_" + name[-1], "PENDIENTE")

        def get_by_id(self, _document_id):
            return {"status": "ACEPTADO", "fileName": self.filename}

    def delayed_archive(*args, **kwargs):
        archive_started.set()
        assert release_archive.wait(10)

    monkeypatch.setattr(worker, "_provider", lambda document, *args, **kwargs: Provider(document))
    monkeypatch.setattr(worker, "save_artifacts", delayed_archive)
    assert worker.run_once(SessionLocal, settings=settings)
    assert worker.run_once(SessionLocal, settings=settings)

    def track_cycle(*args, **kwargs):
        worked = worker.run_once(*args, **kwargs)
        if not worked and kwargs["artifacts_only"] is False:
            sales_idle.set()
        return worked

    monkeypatch.setattr(runner, "run_once", track_cycle)
    with runner.pilot_worker(SessionLocal):
        try:
            assert sales_idle.wait(3) and archive_started.wait(3)
            with SessionLocal() as db:
                api.create(invoice_intent(db, actor, next_sale), "another-sale", actor, db)
            assert second_sent.wait(1)
            assert len(sent) == 2 and len(set(sent)) == 2
        finally:
            release_archive.set()


def test_due_poll_precedes_a_later_sale(pilot, actor, tenant):
    settings, sale, _ = pilot
    with SessionLocal.begin() as db:
        first, _ = reserve(db, actor, sale, document_type="01", customer=BUYER)
        first.provider_document_id, first.local_status = "synthetic_first", "pending"
        first_job = db.scalar(select(FiscalJob).where(FiscalJob.document_id == first.id))
        first_job.kind = "poll"
        first_job.available_at = datetime.now(timezone.utc) - timedelta(seconds=3)
        next_sale = add_sale(db, tenant, number="SYN-2")
        reserve(db, actor, next_sale.id, key="another-sale", document_type="01", customer=BUYER)
    claim = worker.claim_job(SessionLocal, settings, artifacts_only=False)
    assert claim[4:] == ("poll", first.id)


def test_successful_pending_reads_do_not_exhaust_the_retry_budget_for_429(pilot, actor, monkeypatch):
    settings, sale, _ = pilot
    with SessionLocal.begin() as db:
        doc, _ = reserve(db, actor, sale, document_type="01", customer=BUYER)
        filename = doc.file_name
    start = datetime.now(timezone.utc) + timedelta(seconds=1)
    elapsed = 0
    monkeypatch.setattr(worker, "_now", lambda: start + timedelta(seconds=elapsed))
    class Provider:
        def send_bill(self, *args, **kwargs):
            return BillSubmission("synthetic_late", "PENDIENTE")

        def get_by_id(self, _document_id):
            if elapsed == 8:
                raise ProviderError("PROVIDER_RATE_LIMIT", retryable=True, retry_at=start + timedelta(seconds=38))
            return {"fileName": filename, "status": "ACEPTADO" if elapsed >= 38 else "PENDIENTE"}

    def cycle(delay=None):
        return worker.run_once(SessionLocal, lambda _: Provider(), settings, on_next_due=delay)

    assert cycle()
    for elapsed in range(9):
        assert cycle()
    due = []
    assert not cycle(due.append) and due == [30]
    elapsed = 38
    assert cycle()
    with SessionLocal() as db:
        assert db.get(FiscalDocument, doc.id).local_status == "accepted"
