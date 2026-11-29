"""Create the first owner's device access from the isolated pilot's private console."""
import getpass
import secrets
import sys
import warnings

from fastapi import Response
from pydantic import ValidationError
from sqlalchemy import select

from app.auth import AuthContext
from app.database import SessionLocal
from app.device_api import PairingCreate, create_link
from app.fiscal.config import FiscalSettings
from app.models import PairedDevice, StaffMember, utcnow
from app.schemas import StaffMemberCreate
from app.services import audit
from app.settings_service import lock_staff_business, replace_staff_access, staff_roles, verify_pin_hash
from app.staff_pin import assign_pin
from scripts.isolated_pilot import check_scope, prepare


def initial_link(db, person):
    lock_staff_business(db, 1)
    check_scope(db.connection(), allow_empty=False)
    if db.scalar(select(PairedDevice.id).where(PairedDevice.paired_at.is_not(None)).limit(1)):
        raise ValueError("PILOT_DEVICE_ALREADY_ACTIVATED")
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
        member = StaffMember(business_id=1, first_name=person.first_name, last_name=person.last_name)
        assign_pin(db, member, pin)
        db.add(member)
        db.flush()
        replace_staff_access(db, member, roles=["owner"], branch_ids=[1])
        audit(db, None, "pilot.owner.created", "staff_member", member.id, 1, branch_id=1,
              actor_display_name="Consola privada del piloto")
    db.flush()
    actor = AuthContext(f"staff:{member.id}", "owner", 1, 1, staff_member_id=member.id)
    # The standard pairing flow commits the owner, permissions, device and audit together.
    return create_link(PairingCreate(branch_id=1), Response(), secrets.token_urlsafe(24), actor, db)["url"]


def main():
    if not all(stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr)):
        raise SystemExit("Abre una consola privada interactiva del piloto.")
    try:
        prepare(migrate=False)
        if FiscalSettings.from_env().production_issuance_enabled:
            raise SystemExit("Pausa la emisión antes de configurar el acceso inicial.")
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
        raise SystemExit("Revisa los nombres, los apellidos y el formato del PIN.") from None
    except Exception as exc:
        code = str(exc) if type(exc) in (RuntimeError, ValueError) else ""
        safe = code if code.startswith("PILOT_") and code.replace("_", "").isalnum() else type(exc).__name__
        raise SystemExit(f"No se pudo crear el acceso inicial ({safe}).") from None
    print("Abre este enlace en el dispositivo del dueño durante los próximos 10 minutos.")
    print(url)


if __name__ == "__main__":
    main()
