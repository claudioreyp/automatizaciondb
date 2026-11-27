"""Staff confirmations are tenant-scoped. Only a mailbox proof can bind a provider identity."""
import hashlib
import hmac
import secrets
import smtplib
import ssl
from datetime import timedelta
from email.message import EmailMessage
from html import escape
from time import time
from urllib.parse import urlencode, urlsplit

import httpx
from argon2 import PasswordHasher
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, SecretStr, model_validator
from sqlalchemy import case, delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .auth_sessions import provider_headers
from .config import get_settings
from .database import get_db
from .device_auth import aware, digest, secret
from .models import Business, Invitation, Membership, StaffCodeLimit, StaffEmailConfirmation, StaffMember, utcnow
from .services import audit
from .settings_service import lock_staff_business, staff_roles

router = APIRouter(tags=["staff access"])
INVALID = "La confirmación venció o no es válida. Solicita un nuevo correo."


def code_digest(member_id, token_hash, code):
    return hmac.new(secret(), f"staff-code:{member_id}:{token_hash}:{code}".encode(), hashlib.sha256).hexdigest()


def email_code_lookup(email, code):
    return hmac.new(secret(), f"staff-recipient-code:{email}:{code}".encode(), hashlib.sha256).hexdigest()


def revoke_email(db, member):
    if member.auth_user_id:
        db.execute(update(Membership).where(
            Membership.business_id == member.business_id, Membership.auth_user_id == member.auth_user_id,
        ).values(active=False))
    if member.email:
        db.execute(update(Invitation).where(
            Invitation.business_id == member.business_id, Invitation.email == member.email,
            Invitation.status == "pending",
        ).values(status="superseded"))
    db.execute(delete(StaffEmailConfirmation).where(StaffEmailConfirmation.staff_member_id == member.id))
    member.auth_user_id = None


def issue_confirmation(db, member, initial_password=None):
    row = db.get(StaffEmailConfirmation, member.id)
    if row is None:
        row = StaffEmailConfirmation(staff_member_id=member.id)
        db.add(row)
    if initial_password:
        row.password_hash = PasswordHasher().hash(initial_password.get_secret_value())
    if not row.password_hash:
        raise HTTPException(422, "Ingresa la contraseña inicial para el nuevo acceso por correo.")
    db.execute(update(Invitation).where(
        Invitation.business_id == member.business_id, Invitation.email == member.email,
        Invitation.status == "pending",
    ).values(status="superseded"))
    token = secrets.token_urlsafe(32)
    code = f"{secrets.randbelow(1_000_000):06d}"
    row.email = member.email
    row.token_hash = digest(token)
    row.code_hash = code_digest(member.id, row.token_hash, code)
    row.code_lookup = email_code_lookup(member.email, code)
    row.issued_at = utcnow()
    row.expires_at = row.issued_at + timedelta(minutes=30)
    row.attempts = 0
    row.delivery_status = "pending"
    db.flush()
    return row, token, code


def pos_origin():
    cfg = get_settings()
    url = urlsplit(cfg.pos_public_base_url or cfg.invite_redirect_url)
    if (not url.hostname or url.username or url.password or url.scheme not in {"https", "http"}
            or (not cfg.is_development and url.scheme != "https")):
        raise HTTPException(503, "Configura la dirección pública HTTPS del POS.")
    return f"{url.scheme}://{url.netloc}"


def deliver_confirmation(email, member_id, token, code, business_name):
    cfg = get_settings()
    if not cfg.smtp_host or not cfg.smtp_from:
        return "not_configured"
    origin = pos_origin()
    link = f"{origin}/invitacion#" + urlencode({"staff_token": token, "invitation_id": member_id})
    msg = EmailMessage()
    msg["From"] = f"Escalar AI POS <{cfg.smtp_from}>"
    msg["To"] = email
    msg["Subject"] = "Confirma tu acceso a Escalar AI POS"
    msg.set_content(f"Confirma tu acceso a {business_name} en Escalar AI POS.\n{link}\n"
                    f"También puedes ingresar el código {code} en {origin}/invitacion?personal=1. Vence en 30 minutos.\n"
                    "Si ya tienes una cuenta, usarás tu contraseña habitual. Si no esperabas este correo, puedes ignorarlo.")
    msg.add_alternative(f"""<div style="font-family:Arial,sans-serif;max-width:480px;margin:auto;color:#202525">
        <img src="{escape(origin)}/brand/escalar-wordmark-v1.png" width="174" alt="Escalar AI POS">
        <h2>Confirma tu acceso a {escape(business_name)}</h2>
        <p>El equipo te invitó a trabajar en Escalar AI POS.</p>
        <p><a style="display:inline-block;background:#26784c;color:white;padding:12px 20px;border-radius:6px" href="{escape(link)}">Confirmar correo</a></p>
        <p>En otro dispositivo, abre la <a href="{escape(origin)}/invitacion?personal=1">confirmación de personal</a>
        e ingresa el código <strong>{code}</strong>. Vence en 30 minutos.</p>
        <p>Si ya tienes una cuenta, usarás tu contraseña habitual. Si no esperabas este correo, puedes ignorarlo.</p></div>""", subtype="html")
    try:
        tls = ssl.create_default_context()
        if cfg.smtp_port == 465:
            connection = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=10, context=tls)
        else:
            connection = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=10)
        with connection as smtp:
            if cfg.smtp_port != 465:
                smtp.starttls(context=tls)
            if cfg.smtp_username:
                smtp.login(cfg.smtp_username, cfg.smtp_password or "")
            smtp.send_message(msg)
    except (OSError, smtplib.SMTPException):
        return "failed"
    return "sent"


def provider_identity(email, password_hash, signup_id):
    """Create after confirmation; never update or reset an existing account."""
    cfg = get_settings()
    headers = provider_headers()
    base = f"{cfg.supabase_url.rstrip('/')}/auth/v1/admin/users"
    try:
        with httpx.Client(timeout=10, headers=headers) as client:
            result = client.post(base, json={"email": email, "password_hash": password_hash,
                "email_confirm": True, "app_metadata": {"staff_signup": signup_id}})
            existing = False
            if result.status_code in (409, 422):
                error = result.json()
                existing = error.get("error_code", error.get("code")) in ("email_exists", "user_already_exists")
            if existing:
                page = 1
                while True:
                    result = client.get(base, params={"filter": email, "page": page, "per_page": 100})
                    result.raise_for_status()
                    records = result.json()["users"]
                    exact = [r for r in records if (r.get("email") or "").casefold() == email.casefold()]
                    if exact or len(records) < 100:
                        break
                    page += 1
            else:
                result.raise_for_status()
                exact = [result.json()]
            if (len(exact) != 1 or (exact[0].get("email") or "").casefold() != email.casefold()
                    or not exact[0].get("id") or not exact[0].get("email_confirmed_at") or exact[0].get("deleted_at")):
                raise HTTPException(409, "Completa la verificación de tu cuenta de correo e inténtalo nuevamente.")
            # A previous create may have reached Auth before the local transaction was retried.
            created_by_this_invitation = exact[0].get("app_metadata", {}).get("staff_signup") == signup_id
            return exact[0]["id"], existing and not created_by_this_invitation
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        raise HTTPException(503, "El servicio de acceso no pudo confirmar la identidad. Intenta nuevamente.") from None


def send_password_reset(email):
    cfg = get_settings()
    headers = provider_headers()
    try:
        reply = httpx.post(f"{cfg.supabase_url.rstrip('/')}/auth/v1/recover", headers=headers,
            params={"redirect_to": f"{pos_origin()}/recuperar-contrasena"}, json={"email": email}, timeout=10)
        if reply.status_code == 429:
            raise HTTPException(429, "Espera un momento antes de solicitar otro correo.")
        reply.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(503, "No se pudo solicitar el correo de recuperación.") from None


class Confirmation(BaseModel):
    token: SecretStr | None = Field(default=None, min_length=30, max_length=160)
    email: str | None = Field(default=None, max_length=240)
    code: SecretStr | None = Field(default=None, min_length=6, max_length=6)
    invitation_id: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def proof(self):
        if self.token and not self.email and not self.code:
            return self
        if not self.token and self.email and self.code:
            code = self.code.get_secret_value()
            if code.isascii() and code.isdigit():
                return self
        raise ValueError("Ingresa el enlace o tu correo y el código de seis dígitos.")


def limit_code_requests(db, ip, email):
    # Fixed-size keyed buckets bound storage for unknown emails and remote addresses.
    # Increment independently of the verification transaction (including on invalid proofs).
    insert = pg_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
    window = int(time() // 900)
    table = StaffCodeLimit
    limited = False
    for offset, value, limit in [(0, ip, 100), (65536, email, 12)]:
        bucket = offset + int.from_bytes(hmac.digest(secret(), value.encode(), "sha256")[:2], "big")
        stmt = insert(table).values(bucket=bucket, window=window, count=1).on_conflict_do_update(
            index_elements=[table.bucket], set_={"window": window, "count": case(
                (table.window == window, table.count + 1), else_=1)}).returning(table.count)
        if db.scalar(stmt) > limit:
            limited = True
    db.commit()
    if limited:
        raise HTTPException(429, "Demasiados intentos. Espera quince minutos.")


@router.post("/staff-invitations/confirm")
def confirm_staff(payload: Confirmation, request: Request, response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    email = (payload.email or "").strip().lower()
    rows = select(StaffEmailConfirmation.staff_member_id, StaffMember.business_id).join(
        StaffMember, StaffMember.id == StaffEmailConfirmation.staff_member_id)
    if payload.token:
        token_hash = digest(payload.token.get_secret_value())
        rows = rows.where(StaffEmailConfirmation.token_hash == token_hash)
    else:
        limit_code_requests(db, request.client.host if request.client else "unknown", email)
        rows = rows.where(StaffEmailConfirmation.email == email, StaffEmailConfirmation.expires_at > utcnow())
    if payload.invitation_id:
        rows = rows.where(StaffEmailConfirmation.staff_member_id == payload.invitation_id)
    candidates = db.execute(rows.limit(2)).all()
    if len(candidates) > 1 and payload.code:
        # The recipient can work in several restaurants. Select by recipient and code
        # without scanning or leaking the names of their other restaurants.
        lookup = email_code_lookup(email, payload.code.get_secret_value())
        candidates = db.execute(rows.where(StaffEmailConfirmation.code_lookup == lookup).limit(2)).all()
        if not candidates:
            db.execute(update(StaffEmailConfirmation).where(StaffEmailConfirmation.email == email,
                StaffEmailConfirmation.expires_at > utcnow(), StaffEmailConfirmation.attempts < 5)
                .values(attempts=StaffEmailConfirmation.attempts + 1))
            db.commit()
    if len(candidates) != 1:
        raise HTTPException(400, INVALID)
    member_id, business_id = candidates[0]
    lock_staff_business(db, business_id)
    row = db.get(StaffEmailConfirmation, member_id)
    member = db.get(StaffMember, member_id)
    business = db.get(Business, business_id)
    if (not row or aware(row.expires_at) <= utcnow() or not member.active or member.archived_at
            or not member.email_access or member.email != row.email or member.auth_user_id or business.status != "active"):
        raise HTTPException(400, INVALID)
    if payload.token:
        if not hmac.compare_digest(row.token_hash, token_hash):
            raise HTTPException(400, INVALID)
    elif row.attempts >= 5 or row.email != email:
        raise HTTPException(400, INVALID)
    elif not hmac.compare_digest(row.code_hash, code_digest(member_id, row.token_hash, payload.code.get_secret_value())):
        row.attempts += 1
        db.commit()
        raise HTTPException(400, INVALID)

    subject, existing_account = provider_identity(row.email, row.password_hash, digest("signup:" + row.token_hash))
    if db.scalar(select(Membership.id).where(Membership.auth_user_id == subject, Membership.active.is_(True),
            Membership.business_id == business_id)):
        raise HTTPException(409, "Esta cuenta ya tiene acceso al negocio. Revisa el miembro existente.")
    roles = staff_roles(db, member.id)
    # Branch and permission restrictions are always resolved from this staff record.
    membership = db.scalar(select(Membership).where(Membership.auth_user_id == subject,
        Membership.business_id == business_id, Membership.branch_id.is_(None)))
    if not membership:
        membership = Membership(auth_user_id=subject, business_id=business_id)
        db.add(membership)
    membership.active = True
    membership.role = roles[0] if roles else "staff"
    membership.full_name = f"{member.first_name} {member.last_name}"[:180]
    membership.email = row.email
    member.auth_user_id = subject
    member.version += 1
    db.delete(row)
    audit(db, None, "settings.member.email_confirmed", "staff_member", member.id, business_id,
          actor_display_name=membership.full_name)
    db.commit()
    return {"status": "confirmed", "existing_account": existing_account,
            "business_id": business_id, "email": member.email}
