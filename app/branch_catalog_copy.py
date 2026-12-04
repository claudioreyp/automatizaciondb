"""One-time copies of a branch's editable menu. Stock and order history are local."""
from collections import defaultdict
from contextlib import contextmanager
from copy import deepcopy
from functools import partial
import hashlib
import json
import logging
from pathlib import Path

from anyio import from_thread
from fastapi import HTTPException
import httpx
from sqlalchemy import inspect, select
from sqlalchemy.exc import SQLAlchemyError

from .models import (
    Branch, Category, ComboItem, InventoryItem, Modifier, ModifierGroup, Product,
    ProductModifierGroup, ProductVariant, Promotion, PromotionTarget, RecipeItem,
    ScheduleAssignment, ScheduleShift, ServiceSchedule,
)
from .storage import delete_private_file, load_private_file, store_private_file
from .table_lifecycle import lock_rows


# These are the menu definitions copied across sites. Operational values such as
# available, quantity on hand and version intentionally use destination defaults.
FIELDS = {
    Category: "name color sort_order active",
    InventoryItem: "sku name unit minimum_stock unit_cost active",
    ModifierGroup: "name internal_label minimum maximum required allow_repeats max_per_option sort_order",
    Product: "sku name description price image_url image_storage_path service_channels product_type track_stock preparation_station sort_order",
    Promotion: "name promotion_type discount_type discount_value receive_quantity pay_quantity target_scope starts_on ends_on weekdays service_channels active sort_order",
    ServiceSchedule: "name kind active",
    ProductVariant: "name price_delta active",
    Modifier: "name price_delta active sort_order",
    ComboItem: "quantity sort_order",
    RecipeItem: "quantity",
    ScheduleShift: "day_of_week starts_at ends_at sort_order",
    ProductModifierGroup: "", PromotionTarget: "", ScheduleAssignment: "",
}
ROOTS = (Category, InventoryItem, ModifierGroup, Product, Promotion, ServiceSchedule)
TITLES = {
    Category: "Categorías", InventoryItem: "Ingredientes", ModifierGroup: "Personalizaciones",
    Product: "Productos", Promotion: "Promociones", ServiceSchedule: "Horarios del menú",
}
CHILDREN = (
    (ProductVariant, Product, "product_id"), (Modifier, ModifierGroup, "group_id"),
    (ProductModifierGroup, Product, "product_id"), (RecipeItem, Product, "product_id"),
    (ComboItem, Product, "product_id"), (PromotionTarget, Promotion, "promotion_id"),
    (ScheduleShift, ServiceSchedule, "schedule_id"),
)
REFERENCES = {
    Product: {"category_id": Category},
    ProductModifierGroup: {"group_id": ModifierGroup},
    RecipeItem: {"inventory_item_id": InventoryItem},
    ComboItem: {"component_product_id": Product},
    PromotionTarget: {"product_id": Product, "category_id": Category},
    ScheduleAssignment: {"product_id": Product, "promotion_id": Promotion},
}


def values(row):
    return {key: deepcopy(getattr(row, key)) for key in FIELDS[type(row)].split()}


def normalized(value):
    return " ".join(value.casefold().split())


def label(row):
    return f"{row.sku} · {row.name}" if hasattr(row, "sku") else row.name


class Catalog:
    def __init__(self, db, branch, *, lock):
        self.branch = branch
        self.rows = {}
        self.by_id = {}
        self.children = {}

        def read(model, *conditions):
            statement = select(model).where(*conditions).order_by(*inspect(model).primary_key)
            if lock:
                statement = statement.with_for_update(read=True)
            return list(db.scalars(statement))

        for model in ROOTS:
            conditions = [model.branch_id == branch.id, model.business_id == branch.business_id]
            if model in (Promotion, ServiceSchedule):
                conditions.append(model.archived_at.is_(None))
            self.rows[model] = read(model, *conditions)
        products = self.rows[Product]
        archived_products = [p for p in products if p.archived_at is not None]
        self.archived_product_skus = {normalized(p.sku) for p in archived_products}
        archived_product_ids = {p.id for p in archived_products}
        self.rows[Product] = [p for p in products if p.id not in archived_product_ids]
        schedules = self.rows[ServiceSchedule]
        self.archived_schedule_names = {normalized(name) for name in db.scalars(
            select(ServiceSchedule.name).where(ServiceSchedule.branch_id == branch.id,
                                                ServiceSchedule.archived_at.is_not(None))
        )}
        self.assignments = read(
            ScheduleAssignment, ScheduleAssignment.schedule_id.in_([s.id for s in schedules]),
            ScheduleAssignment.branch_id == branch.id, ScheduleAssignment.business_id == branch.business_id,
        )
        promotion_ids = {p.id for p in self.rows[Promotion]}
        self.assignments = [a for a in self.assignments if a.product_id not in archived_product_ids
                            and (a.promotion_id is None or a.promotion_id in promotion_ids)]
        self.primary_id = next((s.id for s in schedules if s.kind == "primary"), None)
        for model in ROOTS:
            self.by_id[model] = {r.id: r for r in self.rows[model]}
        for model, parent, key in CHILDREN:
            rows = read(model, getattr(model, key).in_(self.by_id[parent]))
            self.rows[model] = rows
            self.children[model] = defaultdict(list)
            for row in rows:
                self.children[model][getattr(row, key)].append(row)

    def fingerprint(self):
        result = [self.branch.id, sorted(self.archived_schedule_names)]
        if self.archived_product_skus:
            result.append(sorted(self.archived_product_skus))
        for model, rows in [*self.rows.items(), (ScheduleAssignment, self.assignments)]:
            fields = list(dict.fromkeys([
                *(c.key for c in inspect(model).primary_key),
                *(c.key for c in model.__table__.columns if c.foreign_keys),
                *FIELDS[model].split(),
            ]))
            result.append([[getattr(row, field) for field in fields] for row in rows])
        return result

    def definition(self, model, row):
        if model is Category:
            return row.active
        if model is InventoryItem:
            return (normalized(row.name), row.unit)
        if model is Product:
            return row.product_type
        fields = values(row)
        fields.pop("name")
        fields.pop("sort_order", None)
        if model is ServiceSchedule:
            fields["shifts"] = sorted((shift.day_of_week, shift.starts_at, shift.ends_at)
                                      for shift in self.children[ScheduleShift][row.id])
        if model is ModifierGroup:
            fields["options"] = sorted(
                json.dumps(values(x), sort_keys=True, default=str)
                for x in self.children[Modifier][row.id]
            )
        if model is Promotion:
            targets = []
            for target in self.children[PromotionTarget][row.id]:
                if target.product_id in self.by_id[Product]:
                    targets.append(("product", self.by_id[Product][target.product_id].sku))
                elif target.category_id in self.by_id[Category]:
                    targets.append(("category", normalized(self.by_id[Category][target.category_id].name)))
            fields["targets"] = sorted(targets)
        return fields


class CatalogCopy:
    def __init__(self, db, source, destination, *, lock=False):
        self.source = Catalog(db, source, lock=lock)
        self.target = Catalog(db, destination, lock=lock)
        self.matches = {model: {} for model in ROOTS}
        self.new = {model: [] for model in ROOTS}
        self.conflicts = []
        # A legacy explicit assignment to the source primary is a menu restriction.
        # Materialize its windows as an additional schedule so the destination's
        # operating hours can change independently and pricing sees the restriction.
        source_additional_names = {normalized(s.name) for s in self.source.rows[ServiceSchedule] if s.kind != "primary"}
        base = f"Horario de la carta · {source.slug}"
        self.primary_menu_name = base
        index = 2
        while normalized(self.primary_menu_name) in source_additional_names:
            self.primary_menu_name = f"{base} ({index})"
            index += 1
        for model in ROOTS:
            self._compare(model)
        for model, references in REFERENCES.items():
            rows = self.source.assignments if model is ScheduleAssignment else self.source.rows[model]
            for row in rows:
                for key, parent in references.items():
                    foreign_id = getattr(row, key)
                    if foreign_id is not None and foreign_id not in self.source.by_id[parent]:
                        self.conflicts.append(f"Revisa una referencia a {TITLES[parent].lower()} fuera del catálogo de origen.")
        state = json.dumps([self.source.fingerprint(), self.target.fingerprint()], default=str, separators=(",", ":"))
        self.revision = hashlib.sha256(state.encode()).hexdigest()

    def _compare(self, model):
        target_by_name = defaultdict(list)
        target_by_sku = {}
        folded_skus = set()
        for row in self.target.rows[model]:
            target_by_name[normalized(row.name)].append(row)
            if hasattr(row, "sku"):
                target_by_sku[row.sku] = row
                folded_skus.add(normalized(row.sku))
        used_ids = set()
        if model is ServiceSchedule:
            new_products = {item.id for item in self.new[Product]}
            new_promotions = {item.id for item in self.new[Promotion]}
            used_schedules = {a.schedule_id for a in self.source.assignments
                              if a.product_id in new_products or a.promotion_id in new_promotions}
            named_schedules = {normalized(item.name) for item in self.source.rows[ServiceSchedule]
                               if item.kind == "additional" and item.id in used_schedules}
        for row in self.source.rows[model]:
            name = row.name
            if model is Product and normalized(row.sku) in self.target.archived_product_skus:
                self.conflicts.append(f"Productos · el código {row.sku} pertenece a un producto eliminado en destino.")
                continue
            if model is ServiceSchedule:
                if row.id not in used_schedules:
                    continue
                if row.id == self.source.primary_id:
                    if not row.active or not self.source.children[ScheduleShift][row.id]:
                        continue  # An active primary without shifts is open all day.
                    name = self.primary_menu_name
                if normalized(name) in self.target.archived_schedule_names:
                    self.conflicts.append(f"Horarios del menú · {name} ya existe archivado en destino.")
                    continue
            candidates = target_by_name[normalized(name)]
            if model is ServiceSchedule and row.id == self.source.primary_id and not candidates:
                expected = {**self.source.definition(model, row), "kind": "additional"}
                # Reserve same-name matches for the ordinary named menu schedules.
                # When several other schedules have equivalent hours, create a
                # dedicated one instead of inheriting an arbitrary local schedule.
                equivalent = [item for item in self.target.rows[model] if item.kind == "additional"
                              and normalized(item.name) not in named_schedules
                              and self.target.definition(model, item) == expected]
                if len(equivalent) == 1:
                    candidates = equivalent
            if hasattr(row, "sku"):
                match = target_by_sku.get(row.sku)
                if not match and (candidates or normalized(row.sku) in folded_skus):
                    self.conflicts.append(f"{TITLES[model]} · revisa el nombre y el código de {label(row)} en destino.")
                    continue
            else:
                if len(candidates) > 1:
                    self.conflicts.append(f"{TITLES[model]} · hay varias coincidencias para {row.name}.")
                    continue
                match = next(iter(candidates), None)
            if match is None:
                self.new[model].append(row)
            else:
                expected = self.source.definition(model, row)
                if model is ServiceSchedule and row.id == self.source.primary_id:
                    expected["kind"] = "additional"
                if match.id in used_ids or expected != self.target.definition(model, match):
                    self.conflicts.append(f"{TITLES[model]} · revisa la coincidencia de {name} en destino.")
                else:
                    self.matches[model][row.id] = match.id
                    used_ids.add(match.id)

    def preview(self):
        preserved = []
        for source_id, target_id in self.matches[Product].items():
            source = self.source.by_id[Product][source_id]
            target = self.target.by_id[Product][target_id]
            description = label(target)
            if source.name != target.name:
                description += f" (en origen: {source.name})"
            preserved.append(description)
        return {
            "revision": self.revision,
            "add": {TITLES[key]: [self.primary_menu_name if key is ServiceSchedule and row.id == self.source.primary_id
                                  else label(row) for row in rows] for key, rows in self.new.items()},
            "preserved_products": preserved,
            "conflicts": list(dict.fromkeys(self.conflicts)),
        }

    def apply(self, db, copy_photo):
        if self.conflicts:
            raise HTTPException(409, "Resuelve las coincidencias dudosas y vuelve a revisar la vista previa.")
        ids = deepcopy(self.matches)
        target = self.target.branch
        scope = {"business_id": target.business_id, "branch_id": target.id}

        def references(model, row):
            return {key: ids[parent][getattr(row, key)] for key, parent in REFERENCES.get(model, {}).items()
                    if getattr(row, key) is not None}

        for model in ROOTS:
            copies = []
            for row in self.new[model]:
                data = values(row)
                if model is Product and row.image_storage_path:
                    data["image_storage_path"] = copy_photo(row.image_storage_path)
                if model is ServiceSchedule and row.id == self.source.primary_id:
                    data.update(kind="additional", name=self.primary_menu_name)
                new = model(**scope, **data, **references(model, row))
                db.add(new)
                copies.append((row.id, new))
            db.flush()
            ids[model].update({old: new.id for old, new in copies})

        for model, parent, key in CHILDREN:
            for new_parent in self.new[parent]:
                for row in self.source.children[model][new_parent.id]:
                    db.add(model(**{key: ids[parent][new_parent.id]}, **values(row), **references(model, row)))
        for assignment in self.source.assignments:
            model = Product if assignment.product_id is not None else Promotion
            original = assignment.product_id if model is Product else assignment.promotion_id
            if original in self.matches[model]:
                continue
            schedule = ids[ServiceSchedule].get(assignment.schedule_id)
            if schedule is None and assignment.schedule_id == self.source.primary_id:
                continue  # The source primary has no effective restriction.
            if schedule is None:
                raise HTTPException(409, "Revisa los horarios asignados al catálogo de origen.")
            db.add(ScheduleAssignment(**scope, schedule_id=schedule, **references(ScheduleAssignment, assignment)))
        db.flush()


def lock_branches(db, *ids):
    # Serializes simultaneous imports into a branch. A stable order also
    # supports opposite-direction copies. Each request uses a DB transaction.
    branches = lock_rows(db, select(Branch).where(Branch.id.in_(ids)).order_by(Branch.id), Branch)
    if len(branches) != len(set(ids)) or any(not branch.active or branch.archived_at for branch in branches):
        raise HTTPException(409, "Las sucursales cambiaron. Comprueba que estén activas.")


@contextmanager
def independent_photos(db):
    paths = []

    def copy_photo(path):
        try:
            data, mime = from_thread.run(load_private_file, path)
            store = partial(store_private_file, category="product-images")
            new = from_thread.run(store, data, f"producto{Path(path).suffix}", mime)
        except (httpx.HTTPError, OSError) as exc:
            raise HTTPException(503, "No se pudo copiar una foto del menú. Vuelve a intentarlo.") from exc
        paths.append(new)
        return new

    try:
        yield copy_photo
    except BaseException:
        try:
            db.rollback()
            # A lost commit acknowledgement can leave a fully saved menu. Only
            # delete staged files when a fresh read confirms they have no owner.
            referenced = set(db.scalars(select(Product.image_storage_path).where(
                Product.image_storage_path.in_(paths)))) if paths else set()
        except SQLAlchemyError:
            referenced = set(paths)
            logging.getLogger(__name__).warning("No se pudo comprobar la referencia de las fotos copiadas")
        for path in set(paths).difference(referenced):
            try:
                from_thread.run(delete_private_file, path)
            except (httpx.HTTPError, OSError):
                logging.getLogger(__name__).warning("Error limpiando una foto de copia incompleta")
        raise
