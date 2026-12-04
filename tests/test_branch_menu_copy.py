from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timezone
from decimal import Decimal
from threading import Barrier

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app import branch_catalog_copy
from app.agent_catalog import complete_catalog
from app.api import apply_branch_menu_copy, preview_branch_menu_copy, serialize_catalog
from app.auth import AuthContext
from app.database import Base, SessionLocal
from app.models import (
    Branch, Business, CashRegister, Category, ComboItem, DiningArea, InventoryItem, Modifier,
    ModifierGroup, Product, ProductModifierGroup, ProductVariant, Promotion, PromotionTarget,
    RecipeItem, ScheduleAssignment, ScheduleShift, ServiceSchedule,
)
from app.schemas import BranchMenuCopy
from app import settings_service


@pytest.fixture
def admin_headers():
    return {"X-Dev-Auth": "test-token", "X-Dev-Role": "superadmin"}


def create(client, tenant, headers, *, copy=False):
    body = {"name": "La Tiendita", "slug": "la-tiendita"}
    if copy:
        body["copy_menu_from_branch_id"] = tenant["branch_id"]
    return client.post("/api/v1/branches", params={"business_id": tenant["business_id"]}, headers=headers, json=body)


@pytest.fixture
def menu(tenant, monkeypatch):
    files = {"original.png": b"fotografia"}

    async def load(path):
        return files[path], "image/png"

    async def store(data, name, mime, *, category):
        path = f"copied-{len(files)}-{name}"
        files[path] = data
        return path

    async def delete(path):
        del files[path]

    for name, function in (("load_private_file", load), ("store_private_file", store), ("delete_private_file", delete)):
        monkeypatch.setattr(branch_catalog_copy, name, function)
    scope = {key: tenant[key] for key in ("business_id", "branch_id")}
    with SessionLocal.begin() as db:
        original = db.get(Product, tenant["product_id"])
        original.available = False
        original.image_storage_path = "original.png"
        original.track_stock = True
        db.add(ProductVariant(product_id=original.id, name="Mediana", price_delta=2, active=True, available=False))
        combo = Product(**scope, category_id=original.category_id, sku="COMBO", name="Dúo", price=25, product_type="combo")
        group = ModifierGroup(**scope, name="Salsa", internal_label="Salsas pizza", minimum=1, maximum=2, required=True)
        promotion = Promotion(**scope, name="Martes doble", promotion_type="buy_x_pay_y", target_scope="products",
                              receive_quantity=2, pay_quantity=1, weekdays=[1], service_channels=["pos_tables"])
        schedule = ServiceSchedule(**scope, name="Sólo almuerzo", kind="additional")
        db.add_all([combo, group, promotion, schedule])
        db.flush()
        db.add_all([
            Modifier(group_id=group.id, name="Ají", price_delta=1, available=False),
            ProductModifierGroup(product_id=original.id, group_id=group.id),
            ComboItem(product_id=combo.id, component_product_id=original.id, quantity=2),
            PromotionTarget(promotion_id=promotion.id, product_id=combo.id),
            ScheduleShift(schedule_id=schedule.id, day_of_week=1, starts_at=time(12), ends_at=time(15)),
            ScheduleAssignment(**scope, schedule_id=schedule.id, promotion_id=promotion.id),
        ])
        branch = db.get(Branch, tenant["branch_id"])
        branch.agent_menu_pdf = {"name": "principal.pdf"}
        branch.whatsapp_status = "connected"
    return files


def test_new_branch_clones_complete_graph_and_private_photo_once(client, tenant, admin_headers, menu):
    response = create(client, tenant, admin_headers, copy=True)
    assert response.status_code == 201, response.text
    target = response.json()["id"]
    assert create(client, tenant, admin_headers, copy=True).json()["id"] == target
    with SessionLocal.begin() as db:
        products = dict(db.execute(select(Product.sku, Product).where(Product.branch_id == target)).all())
        pizza, combo = products["PIZZA"], products["COMBO"]
        assert (pizza.price, pizza.available, pizza.track_stock) == (20, True, True)
        assert db.get(Category, pizza.category_id).branch_id == target
        assert pizza.image_storage_path != "original.png" and menu[pizza.image_storage_path] == menu["original.png"]
        component = db.scalar(select(ComboItem).where(ComboItem.product_id == combo.id))
        assert (component.component_product_id, component.quantity) == (pizza.id, 2)
        recipe = db.scalar(select(RecipeItem).where(RecipeItem.product_id == pizza.id))
        ingredient = db.get(InventoryItem, recipe.inventory_item_id)
        assert (ingredient.branch_id, ingredient.sku, ingredient.quantity, recipe.quantity) == (target, "HARINA", 0, Decimal("0.5"))
        variant = db.scalar(select(ProductVariant).where(ProductVariant.product_id == pizza.id))
        assert (variant.name, variant.available, variant.price_delta) == ("Mediana", True, 2)
        group = db.scalar(select(ModifierGroup).join(ProductModifierGroup).where(ProductModifierGroup.product_id == pizza.id))
        extra = db.scalar(select(Modifier).where(Modifier.group_id == group.id))
        assert (group.branch_id, group.minimum, extra.name, extra.available) == (target, 1, "Ají", True)
        promo = db.scalar(select(Promotion).where(Promotion.branch_id == target))
        assert db.scalar(select(PromotionTarget.product_id).where(PromotionTarget.promotion_id == promo.id)) == combo.id
        schedule = db.get(ServiceSchedule, db.scalar(select(ScheduleAssignment.schedule_id).where(ScheduleAssignment.promotion_id == promo.id)))
        assert (schedule.branch_id, schedule.name) == (target, "Sólo almuerzo")
        assert db.scalar(select(ScheduleShift.starts_at).where(ScheduleShift.schedule_id == schedule.id)) == time(12)
        branch = db.get(Branch, target)
        assert branch.agent_menu_pdf is None and branch.whatsapp_status == "unknown"
        for model in (CashRegister, DiningArea):
            assert db.scalar(select(func.count()).select_from(model).where(model.branch_id == target)) == 1
        db.get(Product, tenant["product_id"]).price = 50
        assert pizza.price == 20
    assert len(menu) == 2


def test_complete_previous_menu_preserves_local_sku_and_retries(client, tenant, admin_headers, menu):
    target = create(client, tenant, admin_headers).json()["id"]
    with SessionLocal.begin() as db:
        existing = Product(business_id=tenant["business_id"], branch_id=target, sku="PIZZA", name="Pizza de la casa", price=77, available=False)
        db.add(existing)
        db.flush()
        local_id = existing.id
    path = f"/api/v1/branches/{target}/menu-copy"
    source_id = tenant["branch_id"]
    preview = client.get(path, params={"source_branch_id": source_id}, headers=admin_headers).json()
    assert preview["add"]["Productos"] == ["COMBO · Dúo"]
    assert preview["preserved_products"] == ["PIZZA · Pizza de la casa (en origen: Pizza)"]
    assert not preview["conflicts"]
    body = {"source_branch_id": source_id, "preview_revision": preview["revision"]}
    first = client.post(path, headers=admin_headers, json=body)
    assert first.status_code == 200, first.text
    assert client.post(path, headers=admin_headers, json=body).json() == first.json()
    with SessionLocal() as db:
        local = db.get(Product, local_id)
        assert (local.name, local.price, local.available, local.image_storage_path) == ("Pizza de la casa", 77, False, None)
        assert not db.scalar(select(ProductVariant.id).where(ProductVariant.product_id == local_id))
        combo = db.scalar(select(Product).where(Product.branch_id == target, Product.sku == "COMBO"))
        assert db.scalar(select(ComboItem.component_product_id).where(ComboItem.product_id == combo.id)) == local_id
    again = client.get(path, params={"source_branch_id": source_id}, headers=admin_headers).json()
    assert not again["conflicts"] and not any(again["add"].values())


def test_ambiguous_stale_and_unauthorized_copies_do_not_write(client, tenant, admin_headers, auth_headers):
    target = create(client, tenant, admin_headers).json()["id"]
    path = f"/api/v1/branches/{target}/menu-copy"
    source_id = tenant["branch_id"]
    def preview(headers=admin_headers, source=source_id):
        return client.get(path, params={"source_branch_id": source}, headers=headers)
    assert preview(auth_headers).status_code == 403
    assert preview({**auth_headers, "X-Dev-Role": "cashier"}).status_code == 403
    assert preview(source=tenant["other_branch_id"]).status_code == 422
    assert preview(source=target).status_code == 422
    old = preview().json()
    with SessionLocal.begin() as db:
        db.add(Product(business_id=tenant["business_id"], branch_id=target, sku="PIZZA-2", name="Pizza", price=43))
    newer = preview().json()
    assert newer["conflicts"]
    for snapshot in (old, newer):
        failed = client.post(path, headers=admin_headers, json={"source_branch_id": source_id, "preview_revision": snapshot["revision"]})
        assert failed.status_code == 409
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(Category).where(Category.branch_id == target)) == 0
        assert db.scalar(select(func.count()).select_from(Product).where(Product.branch_id == target)) == 1


def test_failed_photo_rolls_back_new_branch_and_files(client, tenant, admin_headers, menu, monkeypatch):
    with SessionLocal.begin() as db:
        combo = db.scalar(select(Product).where(Product.sku == "COMBO"))
        combo.image_storage_path = "missing.png"
    async def only_original(path):
        if path not in menu:
            raise FileNotFoundError(path)
        return menu[path], "image/png"
    monkeypatch.setattr(branch_catalog_copy, "load_private_file", only_original)
    response = create(client, tenant, admin_headers, copy=True)
    assert response.status_code == 503, response.text
    with SessionLocal() as db:
        assert db.scalar(select(Branch.id).where(Branch.slug == "la-tiendita")) is None
    assert list(menu) == ["original.png"]


@pytest.mark.parametrize(("new_branch", "equivalent"), [(True, False), (False, False), (False, True)])
def test_legacy_primary_assignments_keep_their_lunch_window(client, tenant, admin_headers, monkeypatch, new_branch, equivalent):
    source_id = tenant["branch_id"]
    scope = {"business_id": tenant["business_id"], "branch_id": source_id}
    with SessionLocal.begin() as db:
        primary = settings_service.get_or_create_primary_schedule(db, db.get(Branch, source_id))
        primary_id = primary.id
        promo = Promotion(**scope, name="Almuerzo", promotion_type="product_discount", target_scope="products",
                          discount_type="percentage", discount_value=10, service_channels=["digital_takeaway"])
        db.add(promo)
        db.flush()
        db.add_all([
            PromotionTarget(promotion_id=promo.id, product_id=tenant["product_id"]),
            ScheduleShift(schedule_id=primary_id, day_of_week=1, starts_at=time(12), ends_at=time(15)),
            ScheduleAssignment(**scope, schedule_id=primary_id, product_id=tenant["product_id"]),
            ScheduleAssignment(**scope, schedule_id=primary_id, promotion_id=promo.id),
        ])

    response = create(client, tenant, admin_headers, copy=new_branch)
    assert response.status_code == 201, response.text
    target_id = response.json()["id"]
    path = f"/api/v1/branches/{target_id}/menu-copy"

    def review_and_copy():
        preview = client.get(path, params={"source_branch_id": source_id}, headers=admin_headers).json()
        assert not preview["conflicts"]
        body = {"source_branch_id": source_id, "preview_revision": preview["revision"]}
        first = client.post(path, headers=admin_headers, json=body)
        assert first.status_code == 200, first.text
        assert client.post(path, headers=admin_headers, json=body).json() == first.json()
        return preview

    if not new_branch:
        with SessionLocal.begin() as db:
            target_primary = settings_service.get_or_create_primary_schedule(db, db.get(Branch, target_id))
            db.add(ScheduleShift(schedule_id=target_primary.id, day_of_week=1, starts_at=time(9), ends_at=time(20)))
            if equivalent:
                lunch = ServiceSchedule(business_id=scope["business_id"], branch_id=target_id, name="Almuerzos del local", kind="additional")
                db.add(lunch)
                db.flush()
                db.add(ScheduleShift(schedule_id=lunch.id, day_of_week=1, starts_at=time(12), ends_at=time(15)))
        assert len(review_and_copy()["add"]["Horarios del menú"]) == (0 if equivalent else 1)
    with SessionLocal() as db:
        target = db.get(Branch, target_id)
        operating = db.scalar(select(ServiceSchedule).where(ServiceSchedule.branch_id == target_id, ServiceSchedule.kind == "primary"))
        windows = db.scalars(select(ScheduleShift).where(ScheduleShift.schedule_id == operating.id)).all()
        assert [(w.starts_at, w.ends_at) for w in windows] == ([] if new_branch else [(time(9), time(20))])
        assignments = db.scalars(select(ScheduleAssignment).where(ScheduleAssignment.branch_id == target_id)).all()
        assert len(assignments) == 2
        assert all(db.get(ServiceSchedule, a.schedule_id).kind == "additional" for a in assignments)
        for hour, inside in [(18, True), (22, False)]:  # Tuesday 13:00 and 17:00 in Lima.
            instant = datetime(2026, 12, 1, hour, tzinfo=timezone.utc)
            monkeypatch.setattr(settings_service, "utcnow", lambda: instant)
            menu = complete_catalog(db, target, serialize_catalog(db, target))
            assert menu["open_now"] is True
            assert menu["products"][0]["schedule_available"] is inside
            assert bool(menu["promotions"]) is inside
    # A subsequent add from the same source reuses the compatible destination schedule.
    with SessionLocal.begin() as db:
        another = Product(**scope, sku="SOPA", name="Sopa", price=5)
        db.add(another)
        db.flush()
        db.add(ScheduleAssignment(**scope, schedule_id=primary_id, product_id=another.id))
    assert review_and_copy()["add"]["Horarios del menú"] == []
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(ServiceSchedule).where(ServiceSchedule.branch_id == target_id)) == 2


def test_unrestricted_primary_never_creates_an_empty_additional_schedule(client, tenant, admin_headers):
    with SessionLocal.begin() as db:
        source = db.get(Branch, tenant["branch_id"])
        primary = settings_service.get_or_create_primary_schedule(db, source)
        db.add(ScheduleAssignment(business_id=source.business_id, branch_id=source.id, schedule_id=primary.id,
                                  product_id=tenant["product_id"]))
    response = create(client, tenant, admin_headers, copy=True)
    assert response.status_code == 201, response.text
    target_id = response.json()["id"]
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(ServiceSchedule).where(ServiceSchedule.branch_id == target_id)) == 1
        assert not db.scalar(select(ScheduleAssignment.id).where(ScheduleAssignment.branch_id == target_id))


def test_incompatible_existing_menu_window_is_flagged_before_copy(client, tenant, admin_headers):
    target = create(client, tenant, admin_headers).json()["id"]
    with SessionLocal.begin() as db:
        source = db.get(Branch, tenant["branch_id"])
        primary = settings_service.get_or_create_primary_schedule(db, source)
        db.add(ScheduleShift(schedule_id=primary.id, day_of_week=1, starts_at=time(12), ends_at=time(15)))
        db.add(ScheduleAssignment(business_id=source.business_id, branch_id=source.id, schedule_id=primary.id,
                                  product_id=tenant["product_id"]))
        name = f"Horario de la carta · {source.slug}"
        db.add(ServiceSchedule(business_id=source.business_id, branch_id=target, name=name, kind="additional"))
    path = f"/api/v1/branches/{target}/menu-copy"
    result = client.get(path, params={"source_branch_id": tenant["branch_id"]}, headers=admin_headers).json()
    assert any(name in message for message in result["conflicts"])
    response = client.post(path, headers=admin_headers,
                           json={"source_branch_id": tenant["branch_id"], "preview_revision": result["revision"]})
    assert response.status_code == 409
    with SessionLocal() as db:
        assert not db.scalar(select(Product.id).where(Product.branch_id == target))


def test_simultaneous_confirmation_of_one_preview_creates_each_product_once(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'menu-copy.db'}",
                           connect_args={"check_same_thread": False, "timeout": 10})
    sessions = sessionmaker(engine, expire_on_commit=False, autoflush=False)
    user = AuthContext("test", "superadmin", None, None)
    barrier = Barrier(2)
    try:
        Base.metadata.create_all(engine)
        with sessions.begin() as db:
            business = Business(name="Prueba", slug="test")
            db.add(business)
            db.flush()
            source = Branch(business_id=business.id, name="Origen", slug="origen")
            target = Branch(business_id=business.id, name="Destino", slug="destino")
            db.add_all([source, target])
            db.flush()
            db.add(Product(business_id=business.id, branch_id=source.id, sku="PAN", name="Pan", price=5))
        with sessions() as db:
            snapshot = preview_branch_menu_copy(target.id, source.id, user, db)
        request = BranchMenuCopy(source_branch_id=source.id, preview_revision=snapshot["revision"])
        def confirm():
            with sessions() as db:
                barrier.wait(timeout=5)
                return apply_branch_menu_copy(target.id, request, user, db)
        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(confirm) for _ in range(2)]
            assert all(job.result(timeout=15)["added"]["Productos"] == 1 for job in requests)
        with sessions() as db:
            assert db.scalar(select(func.count()).select_from(Product).where(Product.branch_id == target.id)) == 1
    finally:
        engine.dispose()
