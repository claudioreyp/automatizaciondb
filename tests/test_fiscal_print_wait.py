"""The browser's wait endpoint can only observe committed, authorized fiscal state."""
import asyncio
from dataclasses import replace

import pytest
from fastapi import Response

from app.database import SessionLocal
from app.errors import CodedHTTPException
from app.fiscal import api, print_updates
from app.fiscal.models import FiscalDocument, FiscalJob
from test_fiscal_core import actor, reserve
from test_fiscal_pilot import pilot


@pytest.fixture
def document_id(pilot, actor):
    with SessionLocal.begin() as db:
        document, _ = reserve(db, actor, pilot[1], document_type="01",
                              customer={"document_type": "RUC", "document_number": "20100070970", "name": "Prueba SAC"})
        return document.id


@pytest.mark.parametrize("signal", [True, False])
def test_wait_releases_connection_and_returns_fresh_state(pilot, actor, document_id, monkeypatch, signal):
    monkeypatch.setattr(api, "_PRINT_WAIT_SECONDS", 2 if signal else .10)
    async def exercise():
        loop = asyncio.get_running_loop()
        read_finished = asyncio.Event()
        with SessionLocal() as reader:
            close = reader.close
            def release():
                close()
                loop.call_soon_threadsafe(read_finished.set)
            monkeypatch.setattr(reader, "close", release)
            response = Response()
            wait = asyncio.create_task(api.wait_for_print(document_id, response, actor, reader))
            await asyncio.wait_for(read_finished.wait(), 1)
            assert not reader.in_transaction()
            with SessionLocal.begin() as writer:
                row = writer.get(FiscalDocument, document_id)
                row.local_status, row.provider_status = "rejected", "RECHAZADO"
            if signal:
                await asyncio.to_thread(print_updates.notify_print_update, document_id)
            view = await asyncio.wait_for(wait, 1)
            assert view["local_status"] == "rejected" and view["id"] == document_id
            assert response.headers["Cache-Control"] == "no-store"
            assert not reader.in_transaction()
    asyncio.run(exercise())
    with SessionLocal() as db:
        assert db.query(FiscalJob).one().status == "queued"


def test_wait_preserves_scope_and_cleans_up_cancelled_readers(pilot, actor, document_id, tenant):
    with SessionLocal() as db, pytest.raises(CodedHTTPException) as error:
        asyncio.run(api.wait_for_print(document_id, Response(), replace(actor, branch_id=tenant["other_branch_id"]), db))
    assert error.value.status_code == 404

    async def observe():
        with print_updates.observe_print_updates(document_id) as listener:
            with print_updates.observe_print_updates(document_id) as other:
                await asyncio.to_thread(print_updates.notify_print_update, "different")
                assert not listener.is_set() and not other.is_set()
                await asyncio.to_thread(print_updates.notify_print_update, document_id)
                await asyncio.wait_for(asyncio.gather(listener.wait(), other.wait()), 1)
        assert document_id not in print_updates._waiters
    asyncio.run(observe())
