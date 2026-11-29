"""Actual PostgreSQL races; only the guarded disposable local harness is allowed."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from threading import Barrier, Event, get_ident

import pytest
from sqlalchemy import event, func, select

from app.auth import AuthContext
from app.database import SessionLocal, engine
from app.errors import CodedHTTPException
from app.fiscal import service
from app.fiscal.config import FiscalSettings
from app.fiscal.models import FiscalAttempt, FiscalDocument, FiscalJob, FiscalSeries
from app.fiscal.schemas import DocumentInput, PreviewInput, SettingsInput
from app.fiscal.transport import MockApiSunatClient
from app.fiscal.worker import run_once
from app.models import Order, OrderItem, Payment


@pytest.fixture
def rehearsal(tenant, tmp_path):
    if engine.dialect.name != "postgresql":
        pytest.skip("Requires the disposable loopback PostgreSQL harness")
    assert os.environ.get("API_TOOLS_LOCAL_PG_TEST") == "true"
    assert engine.url.host == "127.0.0.1" and engine.url.database == "escalar_agent_isolated"
    assert engine.url.username == "api_tools_test"
    user = AuthContext("fiscal-race-owner", "owner", tenant["business_id"], tenant["branch_id"],
                       staff_member_id=1, device_id=1, roles=("owner",))
    settings = SettingsInput(expected_version=0, environment="mock", ruc="20100070970",
        legal_name="Restaurante sintético de concurrencia", address="Calle sintética", ubigeo="150101",
        tax_regime="GENERAL", verification_confirmed=True, verification_note="Configuración sintética comprobada",
        series=[{"document_type": "03", "series": "B001"}])
    ids = []
    with SessionLocal.begin() as db:
        service.save_settings(db, user, settings)
        for index in range(2):
            order = Order(business_id=user.business_id, branch_id=user.branch_id, number=f"RACE-{index}",
                folio=index + 1, status="ready", source="pos", payment_status="paid", channel="takeaway",
                subtotal=Decimal("20"), discount=Decimal("0"), delivery_fee=Decimal("0"),
                delivery_fee_status="final", total=Decimal("20"), version=1)
            db.add(order)
            db.flush()
            ids.append(order.id)
            db.add(OrderItem(order_id=order.id, product_id=tenant["product_id"], product_name="Producto sintético",
                quantity=Decimal("1"), unit_price=Decimal("20"), line_total=Decimal("20")))
            db.add(Payment(business_id=user.business_id, order_id=order.id, method="cash", status="confirmed",
                           amount=Decimal("20")))
    requests = []
    for order_id in ids:
        request = PreviewInput(order_id=order_id, expected_version=1, document_type="03")
        with SessionLocal() as db:
            preview = service.prepare_preview(db, user, request)
        requests.append(DocumentInput.model_validate(request.model_dump() | {"preview_hash": preview["preview_hash"]}))
    configuration = FiscalSettings(enabled=True, root=tmp_path / "private", key_file=tmp_path / "external.key")
    return user, ids, requests, configuration


def issue(user, request, key, barrier=None):
    if barrier:
        barrier.wait(timeout=8)
    try:
        with SessionLocal.begin() as db:
            document = service.create_document(db, user, request, key)
            return {"id": document.id, "number": document.number}
    except CodedHTTPException as error:
        return {"code": error.code}


def test_same_key_four_concurrent_requests_return_one_receipt(rehearsal):
    user, ids, requests, settings = rehearsal
    barrier = Barrier(4)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(issue, user, requests[0], "same-key-four", barrier) for _ in range(4)]
        results = [future.result(timeout=20) for future in futures]
    assert all(row == results[0] for row in results)
    assert "id" in results[0], results
    with SessionLocal() as db:
        assert db.scalar(select(func.count(FiscalDocument.id))) == 1
        assert db.scalar(select(func.count(FiscalJob.id))) == 1
        assert db.scalar(select(FiscalSeries.last_number)) == 1
        assert db.scalar(select(func.count(Payment.id))) == 2


def test_same_sale_different_keys_cannot_reserve_two_documents(rehearsal):
    user, ids, requests, settings = rehearsal
    barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(issue, user, requests[0], f"different-key-{index}", barrier) for index in range(2)]
        results = [future.result(timeout=20) for future in futures]
    assert sum("id" in row for row in results) == 1
    assert [row["code"] for row in results if "code" in row] == ["SALE_ALREADY_FISCALIZED"]
    with SessionLocal() as db:
        assert db.scalar(select(func.count(FiscalDocument.id))) == 1
        assert db.scalar(select(FiscalSeries.last_number)) == 1


def test_two_sales_share_series_without_duplicate_numbers(rehearsal):
    user, ids, requests, settings = rehearsal
    barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(issue, user, request, f"sale-{index}", barrier) for index, request in enumerate(requests)]
        results = [future.result(timeout=20) for future in futures]
    assert sorted(row["number"] for row in results) == [1, 2]
    with SessionLocal() as db:
        documents = list(db.scalars(select(FiscalDocument)))
        assert len({row.file_name for row in documents}) == 2
        assert db.scalar(select(FiscalSeries.last_number)) == 2


def test_version_changed_while_waiting_for_order_lock_is_rejected(rehearsal):
    user, ids, requests, settings = rehearsal
    waiting = Event()
    worker = {"thread": None}

    def observe(connection, cursor, statement, parameters, context, executemany):
        if get_ident() == worker["thread"] and "orders" in statement and "FOR UPDATE" in statement:
            waiting.set()

    event.listen(engine, "before_cursor_execute", observe)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool, SessionLocal() as owner_db:
            order = owner_db.scalar(select(Order).where(Order.id == ids[0]).with_for_update())

            def delayed():
                worker["thread"] = get_ident()
                return issue(user, requests[0], "stale-after-lock")

            future = pool.submit(delayed)
            assert waiting.wait(timeout=8), "Issuance did not reach the order lock"
            order.version = 2
            owner_db.commit()
            result = future.result(timeout=15)
        assert result == {"code": "ORDER_VERSION_CONFLICT"}
        with SessionLocal() as db:
            assert not db.scalar(select(FiscalDocument.id))
            assert db.scalar(select(FiscalSeries.last_number)) == 0
    finally:
        event.remove(engine, "before_cursor_execute", observe)


def test_expired_send_and_late_response_are_fenced_without_second_send(rehearsal):
    user, ids, requests, settings = rehearsal
    result = issue(user, requests[0], "lease-once")
    started, release = Event(), Event()
    calls = []

    class SlowProvider(MockApiSunatClient):
        def send_bill(self, *args, **kwargs):
            calls.append("send")
            started.set()
            assert release.wait(timeout=15)
            return super().send_bill(*args, **kwargs)

    factory = lambda document: SlowProvider(document.snapshot, document.file_name)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run_once, SessionLocal, factory, settings)
        try:
            assert started.wait(timeout=8)
            with SessionLocal.begin() as db:
                job = db.scalar(select(FiscalJob).where(FiscalJob.document_id == result["id"]).with_for_update())
                job.lease_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            # The recovery worker may query, but never resubmits the expired send.
            assert run_once(SessionLocal, settings=settings)
        finally:
            release.set()
        assert future.result(timeout=15)
    assert calls == ["send"]
    with SessionLocal() as db:
        document = db.get(FiscalDocument, result["id"])
        job = db.scalar(select(FiscalJob).where(FiscalJob.document_id == document.id))
        assert document.provider_document_id.startswith("mock_")
        assert document.local_status == "pending"
        assert job.kind == "poll" and job.status == "queued"
        assert db.scalar(select(func.count(FiscalAttempt.id)).where(FiscalAttempt.kind == "send")) == 1
