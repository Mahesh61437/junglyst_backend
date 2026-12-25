from decimal import Decimal
from io import StringIO
from pathlib import Path
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase

from sellers.models import SellerProfile
from .management.commands import update_greenwater_stock as stock_cmd
from .models import Product, ProductVariant

User = get_user_model()


def _sheet_row(sku, name="Plant", stock="10", price="100", **extra):
    return {"SKU": sku, "Name": name, "Stock": stock, "Sale price": price, "Wholesale price": "50", **extra}


class ParseStockSheetTests(SimpleTestCase):
    def test_skips_section_headers_and_blank_rows(self):
        rows = [{"SKU": "Emersed plants", "Name": ""}, {"SKU": "", "Name": ""}, _sheet_row("#GWAE001")]
        parsed = stock_cmd.parse_stock_sheet(rows)
        self.assertEqual([row.sku for row in parsed], ["#GWAE001"])

    def test_parses_numbers(self):
        row = stock_cmd.parse_stock_sheet([_sheet_row("#A", stock="12.0", price="48")])[0]
        self.assertEqual((row.stock, row.price, row.problems), (12, Decimal("48"), []))

    def test_flags_bad_stock_and_price(self):
        row = stock_cmd.parse_stock_sheet([_sheet_row("#A", stock="abc", price="0")])[0]
        self.assertIsNone(row.stock)
        self.assertIsNone(row.price)
        self.assertEqual(len(row.problems), 2)

    def test_negative_stock_is_a_problem(self):
        row = stock_cmd.parse_stock_sheet([_sheet_row("#A", stock="-3")])[0]
        self.assertIn("negative stock", row.problems)

    def test_empty_stock_is_a_problem(self):
        row = stock_cmd.parse_stock_sheet([_sheet_row("#A", stock="")])[0]
        self.assertIn("stock is not a number", row.problems)


class UpdateStockCommandTests(TestCase):
    def setUp(self):
        cache.clear()
        self.seller = User.objects.create_user(
            email="gwa@test.com", username="gwa", password="Pass@12345", role="grower",
        )
        SellerProfile.objects.create(user=self.seller, store_name="Green Water Aquascapes",
                                     slug="green-water-aquascapes")
        self.tmp = tempfile.TemporaryDirectory()
        self.sheet_rows = []

    def tearDown(self):
        self.tmp.cleanup()
        cache.clear()

    def _variant(self, sku, seller=None, name="Plant", stock=1, base_price="10", **extra):
        product = Product.objects.create(name=name, seller=seller or self.seller, description="keep me",
                                         is_active=extra.pop("is_active", True))
        return ProductVariant.objects.create(product=product, name="Standard", sku=sku, stock=stock,
                                             base_price=Decimal(base_price), price=Decimal(base_price), **extra)

    def _run(self, *extra):
        out = StringIO()
        with mock.patch.object(stock_cmd, "read_xlsx_rows", return_value=self.sheet_rows):
            call_command("update_greenwater_stock", "--file", "ignored.xlsx", *extra, stdout=out)
        return out.getvalue()

    def test_updates_stock_and_price_and_recomputes_buyer_price(self):
        variant = self._variant("#GWAE001")
        self.sheet_rows = [_sheet_row("#GWAE001", stock="25", price="48")]
        self._run()
        variant.refresh_from_db()
        self.assertEqual(variant.stock, 25)
        self.assertEqual(variant.base_price, Decimal("48.00"))
        expected_buyer_price = Decimal("48") * (1 + Decimal(str(self.seller.seller_commission_rate)) / 100)
        if self.seller.price_is_buyer_final:
            expected_buyer_price = Decimal("48")
        self.assertEqual(variant.price, expected_buyer_price.quantize(Decimal("0.01")))

    def test_does_not_touch_product_content_or_active_flag(self):
        variant = self._variant("#GWAE001", is_active=False)
        self.sheet_rows = [_sheet_row("#GWAE001", stock="9", price="60")]
        self._run()
        product = Product.all_objects.get(pk=variant.product_id)
        self.assertEqual(product.description, "keep me")
        self.assertFalse(product.is_active)
        variant.refresh_from_db()
        self.assertTrue(variant.is_active)

    def test_dry_run_writes_nothing(self):
        variant = self._variant("#GWAE001")
        self.sheet_rows = [_sheet_row("#GWAE001", stock="25", price="48")]
        output = self._run("--dry-run")
        variant.refresh_from_db()
        self.assertEqual((variant.stock, variant.base_price), (1, Decimal("10.00")))
        self.assertIn("DRY RUN", output)
        self.assertIn("update=1", output)

    def test_unchanged_rows_are_not_rewritten(self):
        self._variant("#GWAE001", stock=5, base_price="48")
        self.sheet_rows = [_sheet_row("#GWAE001", stock="5", price="48")]
        output = self._run()
        self.assertIn("unchanged=1", output)
        self.assertIn("Nothing to update.", output)

    def test_unknown_sku_is_reported_new_and_not_created(self):
        self.sheet_rows = [_sheet_row("#GWAE007", name="Cryptocoryne parva")]
        output = self._run()
        self.assertIn("new=1", output)
        self.assertFalse(ProductVariant.all_objects.filter(sku="#GWAE007").exists())

    def test_new_sku_with_existing_product_name_is_flagged(self):
        self._variant("#GWAE069-1", name="Bucephalandra 'Brownie Red'")
        self.sheet_rows = [_sheet_row("#GWAE142", name="Bucephalandra Brownie Red")]
        output = self._run()
        self.assertIn("under another SKU", output)
        self.assertFalse(ProductVariant.all_objects.filter(sku="#GWAE142").exists())

    def test_sku_owned_by_another_seller_is_never_modified(self):
        other = User.objects.create_user(email="o@test.com", username="other", password="Pass@12345")
        variant = self._variant("#GWAE001", seller=other, stock=3, base_price="7")
        self.sheet_rows = [_sheet_row("#GWAE001", stock="99", price="99")]
        output = self._run()
        variant.refresh_from_db()
        self.assertEqual((variant.stock, variant.base_price), (3, Decimal("7.00")))
        self.assertIn("skipped-other-seller=1", output)

    def test_soft_deleted_variant_is_skipped(self):
        variant = self._variant("#GWAE001", stock=3)
        variant.delete()
        self.sheet_rows = [_sheet_row("#GWAE001", stock="99")]
        output = self._run()
        self.assertIn("skipped-deleted=1", output)
        self.assertEqual(ProductVariant.all_objects.get(sku="#GWAE001").stock, 3)

    def test_invalid_and_duplicate_rows_are_skipped_but_others_still_apply(self):
        good = self._variant("#GWAE001")
        bad = self._variant("#GWAE002", stock=4)
        self.sheet_rows = [
            _sheet_row("#GWAE001", stock="8", price="20"),
            _sheet_row("#GWAE002", stock="oops"),
            _sheet_row("#GWAE001", stock="1", price="1"),
        ]
        output = self._run()
        good.refresh_from_db()
        bad.refresh_from_db()
        self.assertEqual((good.stock, good.base_price), (8, Decimal("20.00")))
        self.assertEqual(bad.stock, 4)
        self.assertIn("invalid=2", output)

    def test_strike_through_price_is_dropped_when_not_above_new_price(self):
        variant = self._variant("#GWAE001", compare_at_price=Decimal("30"))
        self.sheet_rows = [_sheet_row("#GWAE001", stock="5", price="100")]
        self._run()
        variant.refresh_from_db()
        self.assertIsNone(variant.compare_at_price)

    def test_strike_through_price_is_kept_when_still_above_new_price(self):
        variant = self._variant("#GWAE001", compare_at_price=Decimal("500"))
        self.sheet_rows = [_sheet_row("#GWAE001", stock="5", price="100")]
        self._run()
        variant.refresh_from_db()
        self.assertEqual(variant.compare_at_price, Decimal("500.00"))

    def test_writes_report_csv(self):
        self._variant("#GWAE001")
        self.sheet_rows = [_sheet_row("#GWAE001", stock="25", price="48"), _sheet_row("#NEW1")]
        report = Path(self.tmp.name) / "report.csv"
        self._run("--dry-run", "--report", str(report))
        lines = report.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(lines[0], "sku,name,action,sheet_stock,sheet_price,note")
        self.assertEqual(len(lines), 3)
        self.assertIn("update", lines[1])
        self.assertIn("new", lines[2])

    def test_missing_seller_raises(self):
        SellerProfile.objects.all().delete()
        self.sheet_rows = [_sheet_row("#GWAE001")]
        with self.assertRaises(CommandError):
            self._run()

    def test_empty_sheet_raises(self):
        self.sheet_rows = [{"SKU": "Emersed plants", "Name": ""}]
        with self.assertRaises(CommandError):
            self._run()
