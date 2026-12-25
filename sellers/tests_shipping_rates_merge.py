"""Saving only the changed areas of a price table."""
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from sellers.tests_shipping_rates import OWN_URL, both, make_store


class MergeShippingRatesTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.store = make_store('merge-store')
        self.client.force_authenticate(self.store.user)
        self.price = both({'fee': 50}, {'fee': 90})

    def patch(self, rates):
        return self.client.patch(OWN_URL, {'rates': rates}, format='json')

    def test_only_the_sent_areas_change(self):
        self.client.put(OWN_URL, {'rates': {'all': self.price, 'south': self.price, 'KL': self.price}}, format='json')
        cheaper = both({'fee': 10}, {'fee': 20})

        response = self.patch({'KL': cheaper, 'south': None})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data['rates'], {'all': self.price, 'KL': cheaper})

    def test_first_save_and_removal_must_keep_an_all_india_price(self):
        for rates in ({'south': self.price}, {'all': None}):
            with self.subTest(rates=rates):
                self.assertEqual(self.patch(rates).status_code, status.HTTP_400_BAD_REQUEST)

        self.assertEqual(self.patch({'all': self.price}).status_code, status.HTTP_200_OK)
        self.assertEqual(self.patch({'all': None}).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.store.shipping_rates.count(), 2)

    def test_an_area_still_needs_both_columns(self):
        self.assertEqual(self.patch({'all': {'light': {'fee': 1}}}).status_code, status.HTTP_400_BAD_REQUEST)
