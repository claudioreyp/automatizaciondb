"""Prepare the first owner's access from the isolated pilot's private console."""
import argparse
import getpass
import secrets
import sys
import warnings
from datetime import timedelta

from fastapi import Response
from pydantic import ValidationError
from sqlalchemy import func, or_, select

from app.api import create_invitation_record
from app.auth import AuthContext
from app.config import get_settings
from app.database import SessionLocal
from app.device_api import PairingCreate, create_link
from app.fiscal.config import FiscalSettings
from app.fiscal.pilot_owner import first_access_link, new_pin_owner, reserved_invite
from app.fiscal.pilot_scope import POS_ORIGIN
from app.models import Business, Invitation, Membership, PairedDevice, StaffMember, StaffMemberRole, utcnow
from app.schemas import InvitationCreate, StaffMemberCreate
from app.settings_service import lock_staff_business, staff_roles, verify_pin_hash
from scripts.isolated_pilot import check_scope, prepare


def email_owner_exists(db):
    return db.scalar(select(Membership.id).where(
        Membership.role.in_(("owner", "superadmin"))
    ).limit(1)) is not None


def existing_account_link(db, email):
    lock_staff_business(db, 1)
    check_scope(db.connection(), allow_empty=False)
    request = InvitationCreate(email=email.strip().lower(), role="owner", business_id=1, branch_id=1)
    if len(request.email) > 240:
        raise ValueError("PILOT_EMAIL_TOO_LONG")
    origin = (get_settings().pos_public_base_url or "").rstrip("/")
    if origin != POS_ORIGIN:
        raise ValueError("PILOT_PRIVATE_LINK_ORIGIN_MISMATCH")
    # A device owner and a mail owner might be different people. Reconcile such
    # accounts separately instead of silently introducing a second owner.
    if (reserved_invite(db) or email_owner_exists(db)
            or db.scalar(select(StaffMemberRole.staff_member_id).where(StaffMemberRole.role == "owner").limit(1))
            or db.scalar(select(StaffMember.id).where(func.lower(StaffMember.email) == request.email).limit(1))
            or db.scalar(select(Membership.id).where(func.lower(Membership.email) == request.email).limit(1))):
        raise ValueError("PILOT_OWNER_ALREADY_EXISTS")
    pending = db.scalars(select(Invitation).where(
        Invitation.status == "pending", or_(Invitation.role == "owner", Invitation.email == request.email)
    ))
    for invitation in pending:
        if (invitation.email, invitation.role, invitation.branch_id) != (request.email, "owner", 1):
            raise ValueError("PILOT_EXISTING_INVITATION_REQUIRES_REVIEW")
    actor = AuthContext("pilot-private-console", "owner", 1, 1)
    invitation, token = create_invitation_record(db, actor, db.get(Business, 1), request.email, "owner", 1)
    invitation.expires_at = utcnow() + timedelta(minutes=10)
    db.commit()
    return f"{origin}/invitacion#piloto={token}"


def initial_link(db, person):
    lock_staff_business(db, 1)
    check_scope(db.connection(), allow_empty=False)
    if db.scalar(select(PairedDevice.id).where(PairedDevice.paired_at.is_not(None)).limit(1)):
        raise ValueError("PILOT_DEVICE_ALREADY_ACTIVATED")
    if reserved_invite(db) or email_owner_exists(db) or db.scalar(select(Invitation.id).where(
        Invitation.role == "owner", Invitation.status == "pending"
    ).limit(1)):
        raise ValueError("PILOT_OWNER_ALREADY_EXISTS")
    members = list(db.scalars(select(StaffMember).limit(2)))
    pin = person.pin.get_secret_value()
    if members:
        member = members[0]
        if (len(members) != 1 or not member.active or member.archived_at or member.auth_user_id
                or (person.first_name, person.last_name) != (member.first_name, member.last_name)
                or staff_roles(db, member.id) != ["owner"] or not verify_pin_hash(member.pin_hash, pin)):
            raise ValueError("PILOT_OWNER_ALREADY_EXISTS")
        # An expired or lost first link may be replaced before any device has been activated.
        for pending in db.scalars(select(PairedDevice).where(PairedDevice.active.is_(True))):
            pending.active, pending.archived_at = False, utcnow()
            pending.pairing_code_hash = pending.pairing_expires_at = None
    else:
        member = new_pin_owner(db, person.first_name, person.last_name, pin)
    db.flush()
    actor = AuthContext(f"staff:{member.id}", "owner", 1, 1, staff_member_id=member.id)
    # The standard pairing flow commits the owner, permissions, device and audit together.
    return create_link(PairingCreate(branch_id=1), Response(), secrets.token_urlsafe(24), actor, db)["url"]


def main(argv=None):
    if not all(stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr)):
        raise SystemExit("Abre una consola privada interactiva del piloto.")
    parser = argparse.ArgumentParser(description=__doc__)
    method = parser.add_mutually_exclusive_group()
    method.add_argument("--correo-existente", action="store_true", help="Invitar al titular con su cuenta actual del POS")
    method.add_argument("--enlace-pos", action="store_true", help="Invitar al primer titular a elegir su PIN en el POS")
    options = parser.parse_args(argv)
    try:
        prepare(migrate=False)
        if FiscalSettings.from_env().production_issuance_enabled:
            raise SystemExit("Pausa la emisión antes de configurar el acceso inicial.")
        if options.enlace_pos:
            with SessionLocal() as db:
                url = first_access_link(db)
        elif options.correo_existente:
            email = input("Correo existente del dueño autorizado en el POS: ")
            with SessionLocal() as db:
                url = existing_account_link(db, email)
        else:
            first_name, last_name = input("Nombres: "), input("Apellidos: ")
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                pin = getpass.getpass("PIN de 4 dígitos: ")
                if pin != getpass.getpass("Repite el PIN: "):
                    raise SystemExit("Los PIN deben coincidir.")
            person = StaffMemberCreate(first_name=first_name, last_name=last_name, pin=pin, branch_ids=[1])
            with SessionLocal() as db:
                url = initial_link(db, person)
    except ValidationError:
        if options.correo_existente:
            raise SystemExit("Revisa el formato del correo.") from None
        raise SystemExit("Revisa los nombres, los apellidos y el formato del PIN.") from None
    except Exception as exc:
        code = str(exc) if type(exc) in (RuntimeError, ValueError) else ""
        safe = code if code.startswith("PILOT_") and code.replace("_", "").isalnum() else type(exc).__name__
        raise SystemExit(f"No se pudo crear el acceso inicial ({safe}).") from None
    print("Abre este enlace en el dispositivo del dueño durante los próximos 10 minutos.")
    print(url)


if __name__ == "__main__":
    main()
