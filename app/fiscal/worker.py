"""Durable local worker. A lost send lease authorizes reconciliation, not resend."""
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
import hashlib
import logging
import os
import random
import secrets
from sqlalchemy import select
from sqlalchemy.orm import aliased, selectinload
from .config import FiscalSettings, PILOT_RUC, retry_delay
from .models import FiscalArtifact, FiscalAttempt, FiscalDocument, FiscalEvent, FiscalIssuer, FiscalJob
from .print_updates import notify_print_update
from .security import CredentialVault, issuer_credentials, sanitize
from .transport import ApiSunatClient, MockApiSunatClient, ProviderError
from .artifacts import ArtifactStore, download_provider_artifact

logger = logging.getLogger(__name__)

# Seconds after a successful PENDIENTE read. Only the read is repeated, never sendBill.
_PILOT_PENDING_DELAYS = (1,) * 20 + (2, 4, 8, 16, 32, 60) + (120,) * 5 + (300,)


def _now():
    return datetime.now(timezone.utc)


def _event(db, document, event, payload=None):
    db.add(FiscalEvent(document_id=document.id, event=event, payload=sanitize(payload or {})))


def _provider(document, settings, *, issuer=None, http_client=None):
    if settings.hosted or document.environment == "production":
        if (not settings.matches_issuer(issuer) or document.environment != "production"
                or not settings.allows_scope(document.business_id, document.branch_id)
                or (document.business_id, document.branch_id, document.issuer_id, document.ruc) !=
                   (issuer.business_id, issuer.branch_id, issuer.id, issuer.ruc)):
            raise ProviderError("FISCAL_PILOT_SCOPE_MISMATCH", not_sent=True)
        try:
            credentials = issuer_credentials(issuer)
        except ValueError:
            raise ProviderError("FISCAL_CREDENTIAL_UNAVAILABLE", not_sent=True) from None
        return ApiSunatClient(credentials, settings=settings, client=http_client, issuer_ruc=issuer.ruc)
    if document.environment == "mock":
        return MockApiSunatClient(document.snapshot, document.file_name)
    if document.environment != "development":
        raise ProviderError("FISCAL_PRODUCTION_DISABLED", not_sent=True)
    vault = CredentialVault(settings.root, settings.key_file)
    try:
        credentials = vault.load(document.business_id, document.branch_id)
    except ValueError:
        raise ProviderError("FISCAL_CREDENTIAL_UNAVAILABLE", not_sent=True) from None
    return ApiSunatClient(credentials, settings=settings, client=http_client)


def _body(document):
    if document.environment == "mock":
        # This is an internal simulator input, explicitly not an APISUNAT documentBody.
        return {"simulation": True, "snapshot_hash": document.preview_hash}
    try:
        from .body import create_provider_body
        issued = document.issue_time
        if issued and issued.tzinfo is None:
            # SQLite drops the offset on round-trip; all emission reservations are stored in UTC.
            issued = issued.replace(tzinfo=timezone.utc)
        return create_provider_body(document.snapshot, file_name=document.file_name, issue_time=issued)
    except (ImportError, ValueError):
        raise ProviderError("CONTRACT_UNVERIFIED", not_sent=True) from None


def _scoped_jobs(settings):
    query = select(FiscalJob).join(FiscalDocument, FiscalDocument.id == FiscalJob.document_id)
    if settings.commercial:
        return query.where(FiscalDocument.environment == "production")
    if settings.production_scope:
        business_id, branch_id = settings.production_scope
        return query.where(FiscalDocument.business_id == business_id, FiscalDocument.branch_id == branch_id,
                           FiscalDocument.ruc == PILOT_RUC, FiscalDocument.environment == "production")
    return query.where(FiscalDocument.environment.in_(("mock", "development")))


def claim_job(session_factory, settings: FiscalSettings, *, artifacts_only=None, on_next_due=None):
    settings.require_enabled()
    if (settings.root / "RESTORE_RECONCILIATION_REQUIRED").exists():
        return None
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    now = _now()
    scoped = _scoped_jobs(settings)
    if artifacts_only is not None:
        scoped = scoped.where(FiscalJob.kind == "artifacts" if artifacts_only else FiscalJob.kind != "artifacts")
    with session_factory.begin() as db:
        # Recover leases even when the server died between sending and saving the reply.
        expired = db.scalars(scoped.where(FiscalJob.status == "running", FiscalJob.lease_until <= now)
                             .with_for_update(skip_locked=True, of=FiscalJob).limit(20)).all()
        for job in expired:
            document = db.get(FiscalDocument, job.document_id)
            job.fencing_version += 1
            job.lease_hash, job.lease_until = None, None
            if job.kind == "send":
                document.local_status = "unknown"
                job.kind, job.attempts = "reconcile", 0
                _event(db, document, "send_lease_expired", {"outcome": "unknown"})
                for attempt in db.scalars(select(FiscalAttempt).where(FiscalAttempt.document_id == document.id,
                                           FiscalAttempt.kind == "send", FiscalAttempt.finished_at.is_(None))):
                    attempt.finished_at, attempt.outcome = now, "unknown"
                    attempt.error_code = "SEND_LEASE_EXPIRED"
            job.status, job.available_at = "queued", now
        # SessionLocal deliberately disables autoflush; make recovered work claimable now.
        db.flush()
        queue = scoped.where(FiscalJob.status == "queued")
        if settings.commercial and artifacts_only is not True:
            # Multiple web processes can run senders. A higher reservation must
            # not overtake a lower send on the same series, even during backoff.
            earlier = aliased(FiscalDocument)
            earlier_job = aliased(FiscalJob)
            awaiting_send = select(earlier.id).join(earlier_job, earlier_job.document_id == earlier.id).where(
                earlier.environment == FiscalDocument.environment, earlier.ruc == FiscalDocument.ruc,
                earlier.series == FiscalDocument.series, earlier.document_type == FiscalDocument.document_type,
                earlier.number < FiscalDocument.number, earlier_job.kind == "send",
                earlier_job.status.in_(("queued", "running"))).correlate(FiscalDocument).exists()
            queue = queue.where((FiscalJob.kind != "send") | ~awaiting_send)
        if settings.hosted and not settings.production_issuance_enabled:
            queue = queue.where(FiscalJob.kind != "send")
        due = queue.where(FiscalJob.available_at <= now)
        job = db.scalar(due.order_by(FiscalJob.available_at, FiscalJob.id)
                        .with_for_update(skip_locked=True, of=FiscalJob).limit(1))
        if job is None:
            if on_next_due:
                upcoming = db.scalar(queue.with_only_columns(FiscalJob.available_at)
                                     .where(FiscalJob.available_at > now).order_by(FiscalJob.available_at).limit(1))
                if upcoming:
                    if upcoming.tzinfo is None:
                        upcoming = upcoming.replace(tzinfo=timezone.utc)
                    on_next_due(max(0.0, (upcoming - _now()).total_seconds()))
            return None
        document = db.scalar(select(FiscalDocument).where(FiscalDocument.id == job.document_id).with_for_update())
        if document.local_status in {"accepted", "rejected", "exception"} and job.kind != "artifacts":
            job.status = "done"
            return None
        if job.kind == "send" and (document.provider_document_id or document.local_status != "queued"):
            job.kind, job.attempts = ("poll" if document.provider_document_id else "reconcile"), 0
        job.status, job.lease_hash = "running", digest
        job.lease_until = now + timedelta(seconds=settings.lease_seconds)
        job.fencing_version += 1
        job.attempts += 1
        if job.kind == "send":
            document.local_status = "sending"
        attempt = FiscalAttempt(document_id=document.id, kind=job.kind, attempt_number=job.attempts,
                                request={"fileName": document.file_name, "snapshot_hash": document.preview_hash})
        if job.kind in {"poll", "reconcile"} and document.provider_document_id:
            attempt.request["documentId"] = document.provider_document_id
        db.add(attempt)
        db.flush()
        return job.id, digest, job.fencing_version, attempt.id, job.kind, document.id


def run_once(session_factory, provider_factory=None, settings=None, *, artifacts_only=None,
             on_next_due=None, on_artifacts_queued=None, on_pending_ticket=None, http_client=None):
    settings = settings or FiscalSettings.from_env()
    claim = claim_job(session_factory, settings, artifacts_only=artifacts_only, on_next_due=on_next_due)
    if claim is None:
        return False
    job_id, digest, version, attempt_id, kind, document_id = claim
    with session_factory() as db:
        document = db.get(FiscalDocument, document_id)
        # Load the verified connection before leaving the transaction for HTTPS.
        issuer = (db.get(FiscalIssuer, document.issuer_id, options=[selectinload(FiscalIssuer.shared_issuer)])
                  if document.environment == "production" else None)
        if issuer:
            db.expunge(issuer)
        db.expunge(document)
    result, error = None, None
    try:
        provider = provider_factory(document) if provider_factory else _provider(
            document, settings, issuer=issuer, http_client=http_client)
        if kind == "send":
            body = _body(document)
            with session_factory.begin() as db:
                lease = db.scalar(select(FiscalJob).where(FiscalJob.id == job_id).with_for_update())
                if lease.lease_hash != digest or lease.fencing_version != version:
                    raise ProviderError("SEND_LEASE_STALE", not_sent=True)
                attempt = db.get(FiscalAttempt, attempt_id)
                attempt.request = {"fileName": document.file_name, "documentBody": sanitize(body),
                                   "snapshot_hash": document.preview_hash}
            submitted = provider.send_bill(document.file_name, body, contract_verified=document.environment in {"development", "production"})
            result = {"status": submitted.status, "documentId": submitted.document_id}
        elif kind == "poll":
            if not document.provider_document_id:
                raise ProviderError("PROVIDER_DOCUMENT_ID_MISSING")
            result = provider.get_by_id(document.provider_document_id)
            if result.get("fileName") != document.file_name:
                raise ProviderError("PROVIDER_DOCUMENT_MISMATCH")
        elif kind == "reconcile":
            if document.provider_document_id:
                result = provider.get_by_id(document.provider_document_id)
                if result.get("fileName") != document.file_name:
                    raise ProviderError("PROVIDER_DOCUMENT_MISMATCH")
            else:
                matches = provider.find_documents(document.document_type, document.series, document.number)
                matches = [row for row in matches if row.get("fileName") == document.file_name]
                # The documented getAll response does not guarantee an ID. Do not infer one.
                result = {"reconciliation_matches": len(matches), "observed": matches[:2]}
        elif kind == "artifacts":
            save_artifacts(session_factory, document_id, provider, settings)
            result = {"artifacts": "stored"}
        else:
            raise ProviderError("INVALID_JOB_KIND")
        if kind in {"poll", "reconcile"} and "reconciliation_matches" not in result:
            if result.get("status") not in {"PENDIENTE", "ACEPTADO", "RECHAZADO", "EXCEPCION"}:
                raise ProviderError("INVALID_DOCUMENT_RESPONSE")
    except ProviderError as exc:
        error = exc
    except Exception:
        # Application exceptions after beginning a send can hide its result, too.
        error = ProviderError("LOCAL_PROCESSING_FAILED", outcome_unknown=kind == "send")

    artifacts_queued = probe_ticket = False
    with session_factory.begin() as db:
        job = db.scalar(select(FiscalJob).where(FiscalJob.id == job_id).with_for_update())
        current = db.scalar(select(FiscalDocument).where(FiscalDocument.id == document_id).with_for_update())
        attempt = db.get(FiscalAttempt, attempt_id)
        attempt.finished_at = _now()
        attempt.response = sanitize(result or (error.provider_response if error else None) or {})
        attempt.error_code = error.code if error else None
        attempt.outcome = "unknown" if error and error.outcome_unknown else ("error" if error else "received")
        if job.lease_hash != digest or job.fencing_version != version:
            # Retain late evidence without allowing the stale worker to authorize a resend.
            _event(db, current, "late_worker_result", {"attempt_id": attempt_id, "response": result or {}})
            if result and kind == "send" and result.get("documentId") and current.provider_document_id is None:
                current.provider_document_id, current.provider_status = result["documentId"], "PENDIENTE"
                current.local_status = "pending"
                job.kind, job.status, job.attempts, job.available_at = "poll", "queued", 0, _now()
                job.lease_hash, job.lease_until = None, None
                job.fencing_version += 1
            return True
        job.lease_hash, job.lease_until = None, None
        current.version += 1
        if error:
            job.last_error_code = error.code
            failed_attempts = job.attempts
            if (settings.hosted or settings.development_network_allowed) and kind == "poll" and error.retryable:
                # Status may legitimately stay pending through several successful reads.
                failed_attempts = 1
                previous = db.scalars(select(FiscalAttempt.outcome).where(
                    FiscalAttempt.document_id == document_id, FiscalAttempt.kind == "poll",
                    FiscalAttempt.id != attempt_id).order_by(FiscalAttempt.started_at.desc())
                    .limit(max(0, settings.max_attempts - 1)))
                for outcome in previous:
                    if outcome != "error":
                        break
                    failed_attempts += 1
            _event(db, current, "provider_error", {"code": error.code, "outcome_unknown": error.outcome_unknown})
            if kind == "send" and error.outcome_unknown:
                current.local_status = "unknown"
                job.kind, job.status, job.attempts, job.available_at = "reconcile", "queued", 0, _now()
                if error.retry_at:
                    job.available_at = max(job.available_at, error.retry_at)
            elif error.retryable and (kind != "send" or error.not_sent) and failed_attempts < settings.max_attempts:
                job.status = "queued"
                job.available_at = _now() + timedelta(seconds=retry_delay(failed_attempts, random_value=random.random()))
                if error.retry_at:
                    job.available_at = max(job.available_at, error.retry_at)
                if kind == "send":
                    current.local_status = "queued"
            else:
                job.status = "manual_review"
                if kind != "artifacts":
                    current.local_status = "manual_review" if current.local_status != "unknown" else "unknown"
        elif kind == "send":
            # Save the provider ID before any polling or artifact operations.
            current.provider_document_id, current.provider_status = result["documentId"], result["status"]
            current.local_status = "pending"
            job.kind, job.status, job.attempts, job.available_at = "poll", "queued", 0, _now()
            _event(db, current, "provider_received", {"status": "PENDIENTE"})
        elif kind == "artifacts":
            job.status = "done"
        elif "reconciliation_matches" in result:
            job.status = "manual_review"
            current.local_status = "unknown"
            job.last_error_code = "RECONCILIATION_REQUIRES_HUMAN"
            _event(db, current, "reconciliation_incomplete", result)
        else:
            _apply_state(current, result)
            _event(db, current, "provider_status", {"status": current.provider_status})
            if current.provider_status == "PENDIENTE":
                pilot_poll = bool(current.provider_document_id and (settings.hosted
                                  or current.environment == "development" and settings.development_network_allowed))
                probe_ticket = bool(current.environment in {"development", "production"}
                                    and current.document_type in {"01", "03"} and result.get("xml"))
                if not pilot_poll and job.attempts >= settings.max_attempts:
                    job.status = "manual_review"
                    job.last_error_code = "PENDING_REVIEW_REQUIRED"
                else:
                    # A successful read of PENDIENTE can resolve much later. Keep checking
                    # the same ID at the slowest interval until the provider has a result.
                    if pilot_poll:
                        job.kind = "poll"
                        step = min(job.attempts, len(_PILOT_PENDING_DELAYS)) - 1
                        delay = _PILOT_PENDING_DELAYS[step]
                    else:
                        delay = retry_delay(job.attempts, random_value=random.random())
                    job.status, job.available_at = "queued", _now() + timedelta(seconds=delay)
            elif current.provider_status in {"ACEPTADO", "RECHAZADO"}:
                job.kind, job.status, job.attempts, job.available_at = "artifacts", "queued", 0, _now()
                artifacts_queued = True
            else:
                job.status = "done"
        print_state_changed = kind != "artifacts" and (
            current.local_status in {"accepted", "rejected", "exception", "manual_review"}
            or job.status == "manual_review")
    if artifacts_queued and on_artifacts_queued:
        on_artifacts_queued()
    if print_state_changed:
        notify_print_update(document_id)
    if probe_ticket:
        def probe():
            # Early downloads must not use up the sender's HTTP connection pool.
            reader = (ApiSunatClient(provider.credentials, settings=settings, issuer_ruc=provider.issuer_ruc)
                      if on_pending_ticket and provider_factory is None and isinstance(provider, ApiSunatClient)
                      else provider)
            return save_pending_ticket(session_factory, document_id, document.provider_document_id,
                                       result, reader, settings)
        if on_pending_ticket is None:
            probe()
        else:
            on_pending_ticket(document_id, probe)
    return True


def _apply_state(document, result):
    mapping = {"PENDIENTE": "pending", "ACEPTADO": "accepted", "RECHAZADO": "rejected", "EXCEPCION": "exception"}
    if result.get("status") not in mapping:
        raise ProviderError("INVALID_DOCUMENT_RESPONSE")
    document.provider_status = result["status"]
    document.local_status = mapping[document.provider_status]
    document.faults, document.notes = result.get("faults", []), result.get("notes", [])
    for field, key in (("issue_time", "issueTime"), ("response_time", "responseTime")):
        if type(result.get(key)) in {int, float}:
            try:
                setattr(document, field, datetime.fromtimestamp(result[key], timezone.utc))
            except (OverflowError, OSError, ValueError):
                # An invalid optional timestamp cannot erase an accepted/rejected state.
                document.notes = [*document.notes, {"code": "INVALID_PROVIDER_TIMESTAMP", "field": key}]


def _download_link(url, settings):
    hosts = {"back.apisunat.com", "apisunat.com", "www.apisunat.com", "cdn.apisunat.com"}
    hosts.update(host.strip() for host in os.getenv("FISCAL_ARTIFACT_ALLOWED_HOSTS", "").split(",") if host.strip())
    return download_provider_artifact(url, allowed_hosts=hosts, max_bytes=settings.max_artifact_bytes)


def save_pending_ticket(session_factory, document_id, provider_id, metadata, provider, settings):
    """Publish the reconciled XML/PDF pair atomically while the same provider ID is pending."""
    from .thermal_receipts import reserved_thermal_width
    from .thermal_source import signed_receipt

    def still_pending(row):
        return (row is not None and row.local_status == "pending" and row.provider_status == "PENDIENTE"
                and row.provider_document_id == provider_id and row.environment in {"development", "production"}
                and row.file_name == metadata.get("fileName"))

    def has_evidence(db):
        return db.scalar(select(FiscalArtifact.id).where(FiscalArtifact.document_id == document_id,
            FiscalArtifact.kind == "pdf", FiscalArtifact.format == "ticket80mm")) is not None

    with session_factory() as db:
        row = db.get(FiscalDocument, document_id)
        if (not still_pending(row) or metadata.get("status") != "PENDIENTE" or not metadata.get("xml")
                or has_evidence(db) or not reserved_thermal_width(db, row)):
            return
        db.expunge(row)
    try:
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="fiscal-early-pdf") as pool:
            pending_pdf = pool.submit(provider.get_pdf, provider_id, "ticket80mm", row.file_name)
            xml = _download_link(metadata["xml"], settings)
            pdf = pending_pdf.result()
        signed_receipt(row, xml, pdf, require_signature_value=True)
    except ProviderError as error:
        # Some files are still being generated. Keep the ordinary status job independent.
        return error.retry_at
    except Exception as error:
        logger.info("FISCAL_PENDING_TICKET_UNVERIFIED (%s)", type(error).__name__)
        return

    store = ArtifactStore(settings.root, settings.max_artifact_bytes)
    with session_factory.begin() as db:
        current = db.scalar(select(FiscalDocument).where(FiscalDocument.id == document_id).with_for_update())
        if not still_pending(current) or has_evidence(db):
            return
        for kind, fmt, data, mime in (("xml", "", xml, "application/zip" if xml.startswith(b"PK") else "application/xml"),
                                      ("pdf", "ticket80mm", pdf, "application/pdf")):
            db.add(_artifact_row(store, current, kind, data, fmt, mime))
        current.version += 1
        _event(db, current, "thermal_ticket_ready_pending", {"width": 80})
    notify_print_update(document_id)


def save_artifacts(session_factory, document_id, provider, settings=None):
    from .thermal_receipts import reserved_thermal_width
    settings = settings or FiscalSettings.from_env()
    store = ArtifactStore(settings.root, settings.max_artifact_bytes)
    with session_factory() as db:
        document = db.get(FiscalDocument, document_id)
        if document is None or document.local_status not in {"accepted", "rejected"} or not document.provider_document_id:
            raise ProviderError("DOCUMENT_NOT_ACCEPTED")
        accepted_thermal = (document.environment in {"development", "production"}
                            and document.provider_status == "ACEPTADO" and document.local_status == "accepted")
        width = reserved_thermal_width(db, document) if accepted_thermal else None
        existing = set(db.execute(select(FiscalArtifact.kind, FiscalArtifact.format).where(
            FiscalArtifact.document_id == document_id)).tuples())
        accepted_metadata = None
        if width and document.environment == "production" and ("xml", "") not in existing:
            accepted_metadata = _recent_accepted_metadata(db, document, settings)
        db.expunge(document)

    files = [("xml", ""), ("cdr", "")]
    if width:
        other_width = 58 if width == 80 else 80
        files = [("xml", ""), ("pdf", f"ticket{width}mm"), ("pdf", f"ticket{other_width}mm"),
                 ("cdr", ""), ("pdf", "A4"), ("pdf", "A5")]
    elif document.local_status == "accepted":
        files.extend(("pdf", fmt) for fmt in ("A4", "A5", "ticket58mm", "ticket80mm"))
    missing = [file for file in files if file not in existing]
    if not missing:
        return

    if document.environment != "mock":
        metadata = accepted_metadata or provider.get_by_id(document.provider_document_id)
        if metadata.get("fileName") != document.file_name or metadata.get("status") != document.provider_status:
            raise ProviderError("PROVIDER_DOCUMENT_MISMATCH")

    incomplete = None
    def download_link(kind):
        try:
            return _download_link(metadata[kind], settings)
        except ProviderError as error:
            if accepted_metadata and error.code == "ARTIFACT_DOWNLOAD_FAILED":
                # A temporary URL can expire. Retry with a fresh authenticated getById.
                raise ProviderError(error.code, retryable=True) from None
            raise

    if width and ("xml", "") in missing and ("pdf", f"ticket{width}mm") in missing and metadata.get("xml"):
        # Two independent reads of the accepted document. Keep DB storage on this thread.
        # Preserve either successful download even if its companion has to be retried.
        preferred = f"ticket{width}mm"
        xml_error = None
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="fiscal-receipt") as executor:
            first_pdf = executor.submit(provider.get_pdf, document.provider_document_id, preferred, document.file_name)
            try:
                xml = download_link("xml")
            except ProviderError as error:
                xml_error = error
            else:
                _store_row(session_factory, store, document, "xml", xml, "",
                           "application/zip" if xml.startswith(b"PK") else "application/xml")
            try:
                pdf = first_pdf.result()
            except ProviderError as error:
                if error.code not in {"INVALID_PDF_RESPONSE", "PROVIDER_REQUEST_REJECTED"}:
                    raise
                incomplete = error
            else:
                _store_row(session_factory, store, document, "pdf", pdf, preferred, "application/pdf")
        if xml_error:
            raise xml_error
        missing = [file for file in missing if file not in {("xml", ""), ("pdf", preferred)}]
    for kind, fmt in missing:
        if kind == "pdf":
            try:
                content = provider.get_pdf(document.provider_document_id, fmt, document.file_name)
            except ProviderError as error:
                # A print format can fail on its own. Another ticket can verify the same signed XML.
                # Authentication, rate limits and transport errors still stop the batch immediately.
                if not width or error.code not in {"INVALID_PDF_RESPONSE", "PROVIDER_REQUEST_REJECTED"}:
                    raise
                incomplete = incomplete or error
                continue
            media_type = "application/pdf"
        elif document.environment == "mock":
            content = f'<simulation kind="{kind}" document="{document.file_name}">SIN VALOR TRIBUTARIO</simulation>'.encode()
            media_type = "application/xml"
        else:
            if not metadata.get(kind):
                pending = ProviderError("PROVIDER_ARTIFACT_PENDING", retryable=True)
                if not width:
                    raise pending
                incomplete = pending
                continue
            content = download_link(kind)
            media_type = "application/zip" if content.startswith(b"PK") else "application/xml"
        _store_row(session_factory, store, document, kind, content, fmt, media_type)
    if incomplete:
        raise incomplete


def _recent_accepted_metadata(db, document, settings):
    # The preceding authenticated getById already returned the private XML/CDR links.
    # Recheck identity and environment before reusing them. Retries, restarts after
    # the lease window, and older audit records use fresh provider metadata.
    attempt = db.scalar(select(FiscalAttempt).where(FiscalAttempt.document_id == document.id,
        FiscalAttempt.finished_at >= _now() - timedelta(seconds=settings.lease_seconds))
        .order_by(FiscalAttempt.finished_at.desc(), FiscalAttempt.id.desc()).limit(1))
    if (not attempt or attempt.kind not in {"poll", "reconcile"} or attempt.outcome != "received"
            or attempt.request.get("documentId") != document.provider_document_id):
        return None
    metadata = attempt.response or {}
    persona_id = db.scalar(select(FiscalIssuer.provider_persona_id).where(FiscalIssuer.id == document.issuer_id,
        FiscalIssuer.ruc == document.ruc, FiscalIssuer.environment == "production"))
    if (isinstance(metadata, dict) and persona_id and metadata.get("personaId") == persona_id
            and metadata.get("fileName") == document.file_name and metadata.get("production") is True
            and metadata.get("status") == "ACEPTADO" and metadata.get("xml")):
        return metadata
    return None


def _artifact_row(store, document, kind, content, format, media_type):
    if document.environment == "production":
        if not isinstance(content, bytes) or not content or len(content) > store.max_bytes:
            raise ProviderError("INVALID_ARTIFACT_SIZE")
        values = {"storage_path": "postgres", "content": content, "sha256": hashlib.sha256(content).hexdigest(),
                  "byte_size": len(content)}
    else:
        values = store.put(document.business_id, document.branch_id, document.id, kind, content, format)
    return FiscalArtifact(document_id=document.id, kind=kind, format=format, media_type=media_type, **values)


def _store_row(session_factory, store, document, kind, content, format, media_type):
    with session_factory.begin() as db:
        # Serialize artifact registration per document; content files are create-only.
        db.scalar(select(FiscalDocument).where(FiscalDocument.id == document.id).with_for_update())
        row = db.scalar(select(FiscalArtifact).where(FiscalArtifact.document_id == document.id,
                         FiscalArtifact.kind == kind, FiscalArtifact.format == format))
        if row is not None:
            return
        db.add(_artifact_row(store, document, kind, content, format, media_type))
    if document.local_status == "accepted" and kind in {"xml", "pdf"}:
        notify_print_update(document.id)
