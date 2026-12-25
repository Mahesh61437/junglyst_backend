"""
Management command: update_greenwater_stock

Updates stock and price of EXISTING Green Water Aquascapes variants from the
seller's stock sheet (columns: SKU, Name, Stock, Sale price, Wholesale price;
rows with a SKU but no name are section headers such as "Emersed plants").

Only `stock` and `base_price` (the seller's sale price; the buyer price is
recomputed by ProductVariant.save) are touched. Descriptions, images, categories
and the active/draft flags are left alone. SKUs that are not in the database are
reported as NEW and are NOT created (use import_greenwater / the seller upload
flow for those).

Usage:
    python manage.py update_greenwater_stock --file "GWA STOCK SEP26.xlsx" --dry-run
    python manage.py update_greenwater_stock --file "GWA STOCK SEP26.xlsx" --report out.csv
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Optional

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from .import_greenwater import (
    bulk_import_signals_muted,
    parse_decimal,
    read_xlsx_rows,
)

SELLER_STORE_SLUG = "green-water-aquascapes"

ACTION_UPDATE = "update"
ACTION_UNCHANGED = "unchanged"
ACTION_NEW = "new"
ACTION_INVALID = "invalid"
ACTION_DELETED = "skipped-deleted"
ACTION_FOREIGN = "skipped-other-seller"


@dataclass
class SheetRow:
    sku: str
    name: str
    stock: Optional[int]
    price: Optional[Decimal]
    problems: list[str]


@dataclass
class PlannedChange:
    row: SheetRow
    action: str
    note: str = ""
    variant: object = None


def _normalise(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def parse_stock_sheet(rows: list[dict]) -> list[SheetRow]:
    """Turn raw sheet rows into SheetRow objects, skipping section headers and blanks."""
    parsed: list[SheetRow] = []
    for raw in rows:
        sku = (raw.get("SKU") or "").strip()
        name = (raw.get("Name") or "").strip()
        if not sku or not name:
            continue  # section header or empty line
        problems: list[str] = []
        try:
            stock = int(float(raw.get("Stock")))
            if stock < 0:
                problems.append("negative stock")
                stock = None
        except (TypeError, ValueError):
            problems.append("stock is not a number")
            stock = None
        price = parse_decimal(raw.get("Sale price"))
        if price is None:
            problems.append("sale price missing or not positive")
        parsed.append(SheetRow(sku=sku, name=name, stock=stock, price=price, problems=problems))
    return parsed


def plan_changes(rows: list[SheetRow], variants_by_sku: dict, seller_id, seller_product_names: set[str]) -> list[PlannedChange]:
    """Decide, without touching the database, what should happen to each sheet row."""
    seen_skus: set[str] = set()
    plan: list[PlannedChange] = []
    for row in rows:
        if row.sku in seen_skus:
            plan.append(PlannedChange(row, ACTION_INVALID, "duplicate SKU in sheet"))
            continue
        seen_skus.add(row.sku)
        if row.problems:
            plan.append(PlannedChange(row, ACTION_INVALID, "; ".join(row.problems)))
            continue
        variant = variants_by_sku.get(row.sku)
        if variant is None:
            note = "product with this name exists under another SKU" if _normalise(row.name) in seller_product_names else ""
            plan.append(PlannedChange(row, ACTION_NEW, note))
        elif variant.product.seller_id != seller_id:
            plan.append(PlannedChange(row, ACTION_FOREIGN, "SKU belongs to another seller", variant))
        elif variant.is_deleted:
            plan.append(PlannedChange(row, ACTION_DELETED, "variant is soft-deleted", variant))
        elif variant.stock == row.stock and variant.base_price == row.price:
            plan.append(PlannedChange(row, ACTION_UNCHANGED, "", variant))
        else:
            note = f"stock {variant.stock}->{row.stock}, price {variant.base_price}->{row.price}"
            plan.append(PlannedChange(row, ACTION_UPDATE, note, variant))
    return plan


class Command(BaseCommand):
    help = "Update stock and sale price of existing Green Water Aquascapes variants from the seller's stock sheet."

    def add_arguments(self, parser):
        parser.add_argument("--file", required=True, help="Stock sheet (.xlsx).")
        parser.add_argument("--dry-run", action="store_true", help="Show what would change; write nothing.")
        parser.add_argument("--report", default="", help="Optional CSV path for a per-row report.")

    def handle(self, *args, **options):
        from core.models import Product, ProductVariant
        from sellers.models import SellerProfile

        profile = SellerProfile.objects.select_related("user").filter(slug=SELLER_STORE_SLUG).first()
        if profile is None:
            raise CommandError(f"No seller profile with store slug '{SELLER_STORE_SLUG}'.")
        seller = profile.user

        rows = parse_stock_sheet(read_xlsx_rows(Path(options["file"])))
        if not rows:
            raise CommandError("The stock sheet has no product rows.")

        variants_by_sku = {
            variant.sku: variant
            for variant in ProductVariant.all_objects.select_related("product__seller").filter(
                sku__in=[row.sku for row in rows]
            )
        }
        seller_product_names = {
            _normalise(name)
            for name in Product.objects.filter(seller=seller).values_list("name", flat=True)
        }
        plan = plan_changes(rows, variants_by_sku, seller.id, seller_product_names)

        self.stdout.write(f"Seller : {profile.store_name}")
        counts = {action: sum(1 for change in plan if change.action == action) for action in
                  (ACTION_UPDATE, ACTION_UNCHANGED, ACTION_NEW, ACTION_INVALID, ACTION_DELETED, ACTION_FOREIGN)}
        self.stdout.write("Plan   : " + ", ".join(f"{action}={count}" for action, count in counts.items()))
        for change in plan:
            if change.action in (ACTION_NEW, ACTION_INVALID, ACTION_DELETED, ACTION_FOREIGN):
                self.stdout.write(f"  {change.action.upper():<22} {change.row.sku:<11} {change.row.name}  {change.note}")

        if options["dry_run"]:
            self.stdout.write(self.style.WARNING("DRY RUN — nothing was written."))
        else:
            self._apply(plan)

        if options["report"]:
            self._write_report(Path(options["report"]), plan)
            self.stdout.write(f"Report written to {options['report']}")

    def _apply(self, plan: list[PlannedChange]):
        from django.core.cache import cache
        from core.feed import invalidate_feed_cache

        to_update = [change for change in plan if change.action == ACTION_UPDATE]
        if not to_update:
            self.stdout.write("Nothing to update.")
            return
        with bulk_import_signals_muted(), transaction.atomic():
            for change in to_update:
                variant = change.variant
                variant.stock = change.row.stock
                variant.base_price = change.row.price
                variant.save()  # recomputes the buyer price from the seller's commission settings
                if variant.compare_at_price is not None and variant.compare_at_price <= variant.price:
                    variant.compare_at_price = None  # a strike-through must stay above the selling price
                    variant.save(update_fields=["compare_at_price"])
        cache.clear()
        invalidate_feed_cache()
        self.stdout.write(self.style.SUCCESS(f"Done. updated={len(to_update)}"))

    @staticmethod
    def _write_report(path: Path, plan: list[PlannedChange]):
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["sku", "name", "action", "sheet_stock", "sheet_price", "note"])
            for change in plan:
                writer.writerow([change.row.sku, change.row.name, change.action,
                                 change.row.stock, change.row.price, change.note])
