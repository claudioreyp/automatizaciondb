"""One-use capability issued by the dedicated pilot's private operator console."""
from datetime import timedelta
import re
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, UUID4, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import AuthContext
from ..config import get_settings
from ..database import get_db
from ..device_api import PairingCreate, create_pairing_link, recover_pairing_link, signed_fingerprint
from ..device_auth import aware, digest
from ..models import Invitation, Membership, PairedDevice, StaffMember, utcnow
from ..services import audit
from ..settings_service import lock_staff_business, replace_staff_access, staff_roles, verify_pin_hash
from ..staff_pin import assign_pin
from .config import FiscalSettings
from .pilot_scope import POS_ORIGIN, check_database, check_scope

router = APIRouter()
PURPOSE = "pilot_owner_pin"
CONSOLE = "pilot-private-console"
PENDING = "pilot_pin_pending"
USED = "pilot_pin_used"


class FirstAccess(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    token: SecretStr
    first_name: str = Field(min_length=1, max_length=120)
    last_name: str = Field(min_length=1, max_length=120)
    pin: SecretStr

    @field_validator("token")
    @classmethod
    def valid_token(cls, value):
        if not re.fullmatch(r"[A-Za-z0-9_-]{54}", value.get_secret_value()):
            raise ValueError("Enlace no válido.")
        return value

    @field_validator("pin")
    @classmethod
    def valid_pin(cls, value):
        if not re.fullmatch(r"[0-9]{4}", value.get_secret_value()):
            raise ValueError("Escribe cuatro dígitos.")
        return value


def check_pilot(db):
    settings = FiscalSettings.from_env()
    if (not settings.allows_scope(1, 1) or settings.production_issuance_enabled
            or (get_settings().pos_public_base_url or "").rstrip("/") != POS_ORIGIN):
        raise RuntimeError("PILOT_FIRST_ACCESS_UNAVAILABLE")
    check_database(db.connection())


def reserved_invite(db):
    return db.scalar(select(Invitation.id).where(
        Invitation.role == PURPOSE, Invitation.status == PENDING, Invitation.expires_at > utcnow()).limit(1))


def existing_access(db):
    return (db.scalar(select(StaffMember.id).limit(1)) is not None
            or db.scalar(select(Membership.id).limit(1)) is not None
            or db.scalar(select(PairedDevice.id).where(PairedDevice.active.is_(True)).limit(1)) is not None
            or db.scalar(select(Invitation.id).where(Invitation.status == "pending").limit(1)) is not None)


def capability_hash(token):
    # A regular invitation or device token is never interchangeable with this one.
    return digest(f"{PURPOSE}:{token}")


def first_access_link(db):
    check_pilot(db)
    check_scope(db.connection(), allow_empty=False)
    lock_staff_business(db, 1)
    if existing_access(db) or reserved_invite(db):
        raise ValueError("PILOT_FIRST_ACCESS_ALREADY_EXISTS")
    token = secrets.token_urlsafe(40)
    invite = Invitation(business_id=1, branch_id=1, email="", role=PURPOSE, status=PENDING,
        token_hash=capability_hash(token), expires_at=utcnow() + timedelta(minutes=10), created_by=CONSOLE)
    db.add(invite)
    db.flush()
    audit(db, None, "pilot.owner.link.created", "invitation", invite.id, 1, branch_id=1,
          actor_display_name="Consola privada del piloto")
    db.commit()
    return f"{POS_ORIGIN}/primer-acceso#token={token}"


def new_pin_owner(db, first_name, last_name, pin):
    member = StaffMember(business_id=1, first_name=first_name, last_name=last_name)
    assign_pin(db, member, pin)
    db.add(member)
    db.flush()
    replace_staff_access(db, member, roles=["owner"], branch_ids=[1])
    audit(db, None, "pilot.owner.created", "staff_member", member.id, 1, branch_id=1,
          actor_display_name="Alta privada del piloto")
    db.flush()
    return member


@router.post("/pilot/first-access")
def claim_first_access(body: FirstAccess, request: Request, response: Response,
                       idempotency_key: UUID4 = Header(alias="Idempotency-Key"), db: Session = Depends(get_db)):
    if request.headers.get("origin") != POS_ORIGIN:
        raise HTTPException(403, "Abre el enlace en el POS del piloto.")
    try:
        check_pilot(db)
    except (RuntimeError, ValueError):
        raise HTTPException(404, "Primer acceso no disponible.") from None
    unavailable = HTTPException(410, "El enlace ya no está disponible para esta solicitud.")
    token = body.token.get_secret_value()
    lookup = select(Invitation).where(Invitation.business_id == 1, Invitation.branch_id == 1,
        Invitation.created_by == CONSOLE, Invitation.role == PURPOSE, Invitation.token_hash == capability_hash(token),
        Invitation.status.in_((PENDING, USED)), Invitation.expires_at > utcnow())
    if db.scalar(lookup.with_only_columns(Invitation.id)) is None:
        raise unavailable
    try:
        check_scope(db.connection(), allow_empty=False)
    except RuntimeError:
        raise HTTPException(404, "Primer acceso no disponible.") from None
    lock_staff_business(db, 1)
    invite = db.scalar(lookup.with_for_update())
    if not invite or aware(invite.expires_at) <= utcnow():
        raise unavailable
    pin = body.pin.get_secret_value()
    # The browser's random retry key and original private inputs must all match.
    key = signed_fingerprint([PURPOSE, token, str(idempotency_key), body.first_name, body.last_name, pin])
    response.headers["Cache-Control"] = "no-store"
    if invite.status == USED:
        member = db.scalar(select(StaffMember).where(StaffMember.business_id == 1, StaffMember.active.is_(True),
            StaffMember.archived_at.is_(None), StaffMember.first_name == body.first_name, StaffMember.last_name == body.last_name))
        if member:
            previous = recover_pairing_link(db, f"device.link.1.staff:{member.id}", key, 1, signed_fingerprint({"branch_id": 1}))
            if previous and staff_roles(db, member.id) == ["owner"] and verify_pin_hash(member.pin_hash, pin):
                return {"url": previous["url"]}
        raise unavailable
    if existing_access(db):
        raise HTTPException(409, "El encargado debe revisar el acceso ya registrado en el piloto.")
    member = new_pin_owner(db, body.first_name, body.last_name, pin)
    invite.status, invite.accepted_at = USED, utcnow()
    actor = AuthContext(f"staff:{member.id}", "owner", 1, 1, staff_member_id=member.id)
    # Ordinary pairing commits the invitation, owner, encrypted recovery record and device atomically.
    result = create_pairing_link(PairingCreate(branch_id=1), response, key, actor, db, expires_by=invite.expires_at)
    return {"url": result["url"]}
