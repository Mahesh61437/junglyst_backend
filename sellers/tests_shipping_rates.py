"""The shipping price table: fee rules, who may read and change it, and the data conversion."""
from decimal import Decimal
from importlib import import_module

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from rest_framework import status
from rest_framework.test import APIClient

from sellers.models import (
    SellerProfile, SellerShippingConfig, SellerShippingRate, ShippingDefaultConfig,
)
from sellers.rates import item_classes, needs_area, shipping_fee

User = get_user_model()

OWN_URL = '/api/sellers/shipping-rates/'
LIST_URL = '/api/sellers/shipping-rates/all/'
DEFAULTS_URL = '/api/sellers/shipping-rates/defaults/'
SLAB = {'tier1_max': 1000, 'tier1_fee': 99, 'tier2_max': 2000, 'tier2_fee': 49}


def both(light, heavy):
    return {'light': light, 'heavy': heavy}


class ShippingFeeRuleTests(SimpleTestCase):
    TABLE = {
        'all': both({'fee': 100}, {'fee': 300}),
        'south': both({**SLAB}, {'fee': 150}),
        'KL': both({'fee': 20}, {'fee': 90}),
    }

    def fee(self, state, region, classes=('light',), subtotal=500):
        return shipping_fee(self.TABLE, region, state, set(classes), subtotal)

    def test_state_beats_region_which_beats_all_india(self):
        self.assertEqual(self.fee('KL', 'south'), 20)
        self.assertEqual(self.fee('KA', 'south'), 99)
        self.assertEqual(self.fee('DL', 'north'), 100)

    def test_order_value_boundaries(self):
        for subtotal, expected in ((999, 99), (1000, 49), (1999, 49), (2000, 0)):
            self.assertEqual(self.fee('KA', 'south', subtotal=subtotal), expected, subtotal)

    def test_mixed_order_pays_the_higher_price_once(self):
        self.assertEqual(self.fee('KA', 'south', classes=('light', 'heavy')), 150)

    def test_no_prices_is_free(self):
        self.assertEqual(shipping_fee({}, 'south', 'KA', {'light'}, 10), 0)

    def test_item_categories_map_to_columns(self):
        self.assertEqual(item_classes('light'), {'light'})
        self.assertEqual(item_classes('heavy'), {'heavy'})
        self.assertEqual(item_classes('hybrid'), {'light', 'heavy'})
        self.assertEqual(item_classes(None), {'light'})

    def test_address_is_required_only_when_the_price_depends_on_it(self):
        self.assertFalse(needs_area({'all': {}}, None, None))
        self.assertTrue(needs_area({'all': {}, 'north_east': {}}, None, None))
        self.assertTrue(needs_area({'all': {}, 'KL': {}}, 'south', None))
        self.assertFalse(needs_area(self.TABLE, 'south', 'KL'))


def make_user(username, **fields):
    return User.objects.create_user(
        email=f'{username}@test.com', username=username, password='Pass@12345', **fields,
    )


def make_store(username):
    # is_staff mirrors approved sellers, who must still not reach other stores
    user = make_user(username, role='grower', is_staff=True)
    return SellerProfile.objects.create(user=user, store_name=username, slug=username)


class ShippingRatesApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.store = make_store('alpha')
        self.other = make_store('beta')
        self.admin = User.objects.create_superuser(email='boss@test.com', username='boss', password='Pass@12345')
        self.admin_url = f'/api/sellers/profiles/{self.other.pk}/shipping-rates/'
        self.table = {'all': both(SLAB, {'fee': 200}), 'KL': both({'fee': 0}, {'fee': 80})}

    def put(self, url, rates):
        return self.client.put(url, {'rates': rates}, format='json')

    def test_seller_saves_and_reads_back_their_own_table(self):
        self.client.force_authenticate(self.store.user)

        response = self.put(OWN_URL, self.table)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data['rates']['KL'], both({'fee': 0}, {'fee': 80}))
        self.assertEqual(response.data['rates']['all']['light']['tier2_fee'], 49)
        self.assertEqual(self.client.get(OWN_URL).data['rates'], response.data['rates'])
        self.assertFalse(self.other.shipping_rates.exists())

    def test_saving_replaces_the_table_and_the_latest_save_wins(self):
        self.client.force_authenticate(self.other.user)
        self.put(OWN_URL, self.table)
        self.client.force_authenticate(self.admin)

        response = self.put(self.admin_url, {'all': both({'fee': 70}, {'fee': 90})})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.client.force_authenticate(self.other.user)
        self.assertEqual(self.client.get(OWN_URL).data['rates'], {'all': both({'fee': 70}, {'fee': 90})})

    def test_invalid_tables_are_rejected_and_nothing_changes(self):
        self.client.force_authenticate(self.store.user)
        self.put(OWN_URL, self.table)
        ok = {'fee': 10}
        invalid = {
            'no all-India price': {'south': both(ok, ok)},
            'unknown area': {'all': both(ok, ok), 'mars': both(ok, ok)},
            'missing column': {'all': {'light': ok}},
            'negative': {'all': both({'fee': -1}, ok)},
            'too high': {'all': both({'fee': 5001}, ok)},
            'text': {'all': both({'fee': 'abc'}, ok)},
            'fraction': {'all': both({'fee': '49.5'}, ok)},
            'empty rule': {'all': both({}, ok)},
            'half a slab': {'all': both({'tier1_max': 500, 'tier1_fee': 9}, ok)},
            'both kinds': {'all': both({**SLAB, 'fee': 5}, ok)},
            'second not higher': {'all': both({**SLAB, 'tier2_max': 1000}, ok)},
        }

        for name, rates in invalid.items():
            with self.subTest(name):
                self.assertEqual(self.put(OWN_URL, rates).status_code, status.HTTP_400_BAD_REQUEST)

        self.assertEqual(self.store.shipping_rates.count(), 4)

    def test_sellers_and_staff_cannot_reach_other_stores(self):
        self.client.force_authenticate(self.store.user)

        self.assertEqual(self.client.get(self.admin_url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.put(self.admin_url, self.table).status_code, status.HTTP_403_FORBIDDEN)
        for url in (LIST_URL, DEFAULTS_URL):
            self.assertEqual(self.client.get(url).status_code, status.HTTP_403_FORBIDDEN, url)
        self.assertFalse(self.other.shipping_rates.exists())

    def test_buyers_and_anonymous_are_rejected(self):
        self.assertEqual(self.client.get(OWN_URL).status_code, status.HTTP_401_UNAUTHORIZED)
        self.client.force_authenticate(make_user('buyer', role='collector'))
        self.assertEqual(self.client.get(OWN_URL).status_code, status.HTTP_403_FORBIDDEN)

    def test_superadmin_lists_every_store_without_per_store_queries(self):
        self.client.force_authenticate(self.admin)
        self.put(self.admin_url, self.table)

        with self.assertNumQueries(2):
            response = self.client.get(LIST_URL)

        self.assertEqual([row['store_name'] for row in response.data], ['alpha', 'beta'])
        self.assertEqual(response.data[0]['rates'], {})

    def test_superadmin_reads_the_platform_starting_prices(self):
        ShippingDefaultConfig.objects.update_or_create(item_category='light', defaults=SLAB)
        self.client.force_authenticate(self.admin)

        self.assertEqual(self.client.get(DEFAULTS_URL).data['light'], SLAB)

    def test_django_admin_validation_matches(self):
        for fields in ({}, {'fee': 5, 'tier1_max': 5}, {**SLAB, 'tier2_max': 10}, {**SLAB, 'tier1_fee': 6000}):
            rate = SellerShippingRate(seller=self.store, area='all', item_class='light', **fields)
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                rate.full_clean()


class OldPriceConversionTests(TestCase):
    migration = import_module('sellers.migrations.0025_convert_old_shipping_prices')

    def convert(self):
        self.migration.copy_old_prices(apps, None)

    def test_slabs_and_region_fees_keep_charging_the_same(self):
        store = make_store('gamma')
        SellerProfile.objects.filter(pk=store.pk).update(delivery_fee_south=Decimal('60'))
        SellerShippingConfig.objects.create(seller=store.user, item_category='light', show_nudge_products=True, **SLAB)
        unpriced = make_store('delta')

        self.convert()

        rows = {(rate.area, rate.item_class): rate.as_rule() for rate in store.shipping_rates.all()}
        self.assertEqual(rows[('all', 'light')], {**SLAB, 'show_nudge_products': True})
        self.assertEqual(rows[('all', 'heavy')], {'fee': 0})
        self.assertEqual(rows[('south', 'light')], {'fee': 60})
        self.assertEqual(rows[('south', 'heavy')], {'fee': 60})
        self.assertFalse(unpriced.shipping_rates.exists())

    def test_negative_old_fees_become_zero_and_rerunning_adds_nothing(self):
        store = make_store('epsilon')
        SellerShippingConfig.objects.create(seller=store.user, item_category='light', **{**SLAB, 'tier1_fee': -50})

        self.convert()
        self.convert()

        self.assertEqual(store.shipping_rates.count(), 2)
        self.assertEqual(store.shipping_rates.get(item_class='light').tier1_fee, 0)
