"""Exercise the credential and cash-register migrations over a populated pre-change schema."""
import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from app.database import Base
from app.models import Branch, Business, CashRegister, StaffMember, StaffMemberBranch, StaffMemberRole
from app.settings_service import hash_pin


@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
def test_legacy_members_and_registers_survive(tmp_path, backend):
    if backend == "postgresql" and not os.environ.get("POS_TEST_ASGI_POSTGRES_URL"):
        pytest.skip("Requires the disposable loopback Postgres test cluster")
    url = os.environ["POS_TEST_ASGI_POSTGRES_URL"] if backend == "postgresql" else f"sqlite:///{tmp_path / 'upgrade.db'}"
    engine = sa.create_engine(url)
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    pin_hash = hash_pin("6754")
    try:
        with engine.begin() as conn:
            Base.metadata.create_all(conn)
            config.attributes["connection"] = conn
            db = sa.orm.Session(bind=conn)
            business = Business(slug="migration", name="Synthetic")
            db.add(business)
            db.flush()
            branch = Branch(business_id=business.id, slug="test", name="Test")
            member = StaffMember(business_id=business.id, first_name="Antes", pin_hash=pin_hash)
            db.add_all([member, branch])
            db.flush()
            register = CashRegister(business_id=business.id, branch_id=branch.id, name="Caja")
            db.add_all([register, StaffMemberBranch(business_id=business.id, branch_id=branch.id, staff_member_id=member.id),
                StaffMemberRole(business_id=business.id, role="cashier", staff_member_id=member.id)])
            db.flush()
            member_id, register_id = member.id, register.id
            db.commit()
            db.close()
            command.stamp(config, "pos_staff_registers", purge=True)
            command.downgrade(config, "20261119_0030")
            assert "pin_lookup" not in [x["name"] for x in sa.inspect(conn).get_columns("staff_members")]
            command.upgrade(config, "pos_staff_registers")
            assert conn.execute(sa.text("select pin_hash, pin_lookup from staff_members where id=:id"),
                                {"id": member_id}).one() == (pin_hash, None)
            assert conn.execute(sa.text("select register_id from staff_member_cash_registers where staff_member_id=:id"),
                                {"id": member_id}).scalar_one() == register_id
            assert any(i["name"] == "uq_staff_pin_lookup" and i["unique"] for i in sa.inspect(conn).get_indexes("staff_members"))
            if backend == "postgresql":
                assert conn.execute(sa.text("select relrowsecurity from pg_class where relname in "
                    "('staff_email_confirmations','staff_code_limits','staff_member_cash_registers')")).scalars().all() == [True] * 3
    finally:
        engine.dispose()
