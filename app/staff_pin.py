"""Look up a staff PIN inside its restaurant. Callers hold the staff business lock."""
import hmac

from fastapi import HTTPException
from sqlalchemy import or_, select

from .device_auth import secret
from .models import StaffMember
from .settings_service import hash_pin, verify_pin_hash


def fingerprint(business_id, pin):
    key = secret()
    generation = hmac.digest(key, b"staff-pin-key-id", "sha256").hex()[:12]
    value = hmac.digest(key, f"staff-pin-v1:{business_id}:{pin}".encode(), "sha256").hex()[:50]
    return f"{generation}.{value}"


def matching_staff(db, business_id, pin):
    lookup = fingerprint(business_id, pin)
    active = select(StaffMember).where(
        StaffMember.business_id == business_id, StaffMember.active.is_(True),
        StaffMember.archived_at.is_(None), StaffMember.pin_hash.is_not(None),
    )
    matches = list(db.scalars(active.where(StaffMember.pin_lookup == lookup)))
    # A key rotation also needs the legacy path until each active hash is reindexed.
    prefix = lookup.split(".", 1)[0] + ".%"
    for member in db.scalars(active.where(or_(StaffMember.pin_lookup.is_(None),
                                               StaffMember.pin_lookup.not_like(prefix)))):
        if verify_pin_hash(member.pin_hash, pin):
            matches.append(member)
    return matches, lookup


def assign_pin(db, member, pin):
    matches, lookup = matching_staff(db, member.business_id, pin)
    if any(match.id != member.id for match in matches):
        raise HTTPException(409, "Ese PIN ya está en uso por otro miembro.")
    member.pin_lookup = lookup
    member.pin_hash = hash_pin(pin)
    member.failed_pin_attempts = 0
    member.pin_locked_until = None
