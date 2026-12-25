"""Checkout rules for seller delivery regions and region-based delivery fees."""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from cart.models import Cart, CartItem
from core.models import Product, ProductVariant
from orders.models import Order, SubOrder
from payments.models import PaymentGatewaySettings
from sellers.models import SellerProfile, SellerShippingRate, SellerExcludedState
from shipping.models import ShippingAddress

User = get_user_model()

FAKE_RAZORPAY_ORDER = {"id": "rzp_ord_REGION", "amount": 100000, "currency": "INR"}

SOUTH_ADDRESS = dict(state='Karnataka', pincode='560001', city='Bengaluru')
NORTH_ADDRESS = dict(state='Delhi', pincode='110001', city='New Delhi')
NORTH_EAST_ADDRESS = dict(state='Assam', pincode='781001', city='Guwahati')


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
@patch('orders.views.check_pincode_deliverable', return_value=(True, 'Delivery available.'))
@patch('orders.views.create_razorpay_order', return_value=FAKE_RAZORPAY_ORDER)
@patch('payments.tasks.schedule_payment_checks')
class CheckoutDeliveryRegionTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.buyer = User.objects.create_user(
            email='region-buyer@test.com', username='region-buyer', password='Pass@12345', role='collector',
        )
        self.client.force_authenticate(user=self.buyer)
        seller = User.objects.create_user(
            email='region-seller@test.com', username='region-seller', password='Pass@12345', role='grower',
        )
        self.profile = SellerProfile.objects.create(
            user=seller, store_name='South Greens', slug='south-greens',
            ships_to_north=False, ships_to_north_east=False,
        )
        product = Product.objects.create(name='Anubias', seller=seller, is_active=True, is_draft=False)
        self.variant = variant = ProductVariant.objects.create(
            product=product, name='Standard', base_price=Decimal('200'), price=Decimal('250.00'), stock=10,
        )
        # Order-value price everywhere: the cart subtotal is in the first tier → ₹99
        SellerShippingRate.objects.create(
            seller=self.profile, area='all', item_class='light',
            tier1_max=1000, tier1_fee=99, tier2_max=2000, tier2_fee=49,
        )
        self.cart = Cart.objects.create(user=self.buyer)
        CartItem.objects.create(cart=self.cart, product=product, variant=variant, quantity=2)
        PaymentGatewaySettings.objects.update_or_create(pk=1, defaults={'active_gateway': 'razorpay'})

    def _price(self, area, fee, item_class='light', profile=None):
        SellerShippingRate.objects.create(
            seller=profile or self.profile, area=area, item_class=item_class, fee=fee,
        )

    def _add_to_cart(self, name, item_category):
        product = Product.objects.create(name=name, seller=self.profile.user, is_active=True, is_draft=False)
        variant = ProductVariant.objects.create(
            product=product, name='Standard', base_price=Decimal('100'), price=Decimal('150.00'), stock=5,
            item_category=item_category,
        )
        CartItem.objects.create(cart=self.cart, product=product, variant=variant, quantity=1)

    def _checkout_to(self, address_fields):
        address = ShippingAddress.objects.create(
            user=self.buyer, full_name='Buyer', phone='9876543210', email='region-buyer@test.com',
            address_line1='1 Leaf Lane', **address_fields,
        )
        return self.client.post('/api/orders/checkout/', {
            'cart_id': str(self.cart.id), 'address_id': str(address.id),
        }, format='json')

    def test_blocks_seller_that_does_not_ship_to_address_region(self, *_mocks):
        response = self._checkout_to(NORTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("South Greens doesn't deliver to North India", response.data['error'])
        self.assertFalse(Order.objects.exists())

    def test_allows_seller_shipping_to_address_region_with_slab_fee(self, *_mocks):
        response = self._checkout_to(SOUTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        sub_order = SubOrder.objects.get()
        self.assertEqual(sub_order.shipping_fee, Decimal('99'))

    def test_regional_fee_overrides_slab_fee(self, *_mocks):
        self._price('south', 40)

        response = self._checkout_to(SOUTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        order = Order.objects.get()
        self.assertEqual(order.shipping_fee, Decimal('40'))
        self.assertEqual(order.total_amount, order.subtotal + Decimal('40'))
        self.assertEqual(order.sub_orders.get().seller_total, order.subtotal + Decimal('40'))

    def test_state_fee_overrides_regional_fee(self, *_mocks):
        self._price('south', 40)
        self._price('KA', 25)

        response = self._checkout_to(SOUTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        order = Order.objects.get()
        self.assertEqual(order.shipping_fee, Decimal('25'))
        self.assertEqual(order.total_amount, order.subtotal + Decimal('25'))

    def test_state_fee_for_another_state_is_not_applied(self, *_mocks):
        self._price('KL', 25)

        response = self._checkout_to(SOUTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(SubOrder.objects.get().shipping_fee, Decimal('99'))

    def test_unrecognised_state_cannot_dodge_state_fees(self, *_mocks):
        self._price('KA', 500)

        response = self._checkout_to(dict(state='Nowhere', pincode='560001', city='Bengaluru'))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('valid state', response.data['error'])
        self.assertFalse(Order.objects.exists())

    def test_state_alias_and_casing_still_get_the_state_fee(self, *_mocks):
        self._price('KA', 25)

        response = self._checkout_to(dict(state=' karnataka ', pincode='560001', city='Bengaluru'))

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(SubOrder.objects.get().shipping_fee, Decimal('25'))

    def test_zero_state_fee_beats_a_paid_regional_fee(self, *_mocks):
        self._price('south', 40)
        self._price('KA', 0)

        response = self._checkout_to(SOUTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(SubOrder.objects.get().shipping_fee, Decimal('0'))

    def test_state_fee_does_not_reopen_an_excluded_state(self, *_mocks):
        self._price('KA', 25)
        SellerExcludedState.objects.create(seller=self.profile, state_code='KA')

        response = self._checkout_to(SOUTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Order.objects.exists())

    def test_each_seller_charges_its_own_state_fee(self, *_mocks):
        other = User.objects.create_user(
            email='second-seller@test.com', username='second-seller', password='Pass@12345', role='grower',
        )
        other_profile = SellerProfile.objects.create(user=other, store_name='Fern House', slug='fern-house')
        product = Product.objects.create(name='Fern', seller=other, is_active=True, is_draft=False)
        variant = ProductVariant.objects.create(
            product=product, name='Standard', base_price=Decimal('100'), price=Decimal('150.00'), stock=5,
        )
        CartItem.objects.create(cart=self.cart, product=product, variant=variant, quantity=1)
        self._price('KA', 25)
        self._price('KA', 70, profile=other_profile)

        response = self._checkout_to(SOUTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        fees = {sub.seller.seller_profile.slug: sub.shipping_fee for sub in SubOrder.objects.all()}
        self.assertEqual(fees, {'south-greens': Decimal('25'), 'fern-house': Decimal('70')})
        self.assertEqual(Order.objects.get().shipping_fee, Decimal('95'))

    def test_heavy_item_uses_the_heavy_price(self, *_mocks):
        self._price('south', 40)
        self._price('south', 150, item_class='heavy')
        self.variant.item_category = 'heavy'
        self.variant.save()

        response = self._checkout_to(SOUTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(SubOrder.objects.get().shipping_fee, Decimal('150'))

    def test_mixed_order_pays_only_the_higher_price(self, *_mocks):
        self._price('south', 60)
        self._price('south', 150, item_class='heavy')
        self._add_to_cart('Dragon Stone', 'heavy')

        response = self._checkout_to(SOUTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(SubOrder.objects.get().shipping_fee, Decimal('150'))

    def test_item_marked_hybrid_pays_the_higher_price(self, *_mocks):
        self._price('south', 60)
        self._price('south', 150, item_class='heavy')
        self.variant.item_category = 'hybrid'
        self.variant.save()

        response = self._checkout_to(SOUTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(SubOrder.objects.get().shipping_fee, Decimal('150'))

    def test_no_prices_means_free_delivery(self, *_mocks):
        SellerShippingRate.objects.all().delete()

        response = self._checkout_to(SOUTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(SubOrder.objects.get().shipping_fee, Decimal('0'))

    def test_regional_fee_for_other_region_is_not_applied(self, *_mocks):
        self.profile.ships_to_north_east = True
        self.profile.save()
        self._price('south', 40)

        response = self._checkout_to(NORTH_EAST_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(SubOrder.objects.get().shipping_fee, Decimal('99'))

    def test_zero_regional_fee_means_free_delivery(self, *_mocks):
        self._price('south', 0)

        response = self._checkout_to(SOUTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(SubOrder.objects.get().shipping_fee, Decimal('0'))

    def test_pincode_decides_region_over_mismatched_state(self, *_mocks):
        # State says Karnataka but the pincode is Delhi's — couriers route on pincode.
        response = self._checkout_to(dict(state='Karnataka', pincode='110001', city='Delhi'))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def _guest_checkout_to(self, address_fields):
        """One-time address (guest, or a logged-in buyer not saving it) with inline items."""
        self.client.force_authenticate(user=None)
        address = dict(full_name='Guest', phone='9876543210', email='guest@test.com',
                       address_line1='2 Fern Road', **address_fields)
        return self.client.post('/api/orders/checkout/', {
            'items': [{'variant_id': str(self.variant.id), 'quantity': 1}],
            'guest_info': {'email': 'guest@test.com', 'phone': '9876543210', 'address': address},
            'pincode': address_fields.get('pincode', ''),
        }, format='json')

    def test_one_time_address_outside_seller_regions_is_blocked(self, *_mocks):
        response = self._guest_checkout_to(NORTH_EAST_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("doesn't deliver to North East India", response.data['error'])
        self.assertFalse(Order.objects.exists())

    def test_one_time_address_inside_seller_regions_is_accepted(self, *_mocks):
        response = self._guest_checkout_to(SOUTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_state_decides_region_when_pincode_missing(self, *_mocks):
        response = self._guest_checkout_to(dict(state='Delhi', pincode='', city='New Delhi'))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("doesn't deliver to North India", response.data['error'])


    def test_excluded_state_is_blocked(self, *_mocks):
        SellerExcludedState.objects.create(seller=self.profile, state_code='KL')

        response = self._checkout_to(dict(state='Kerala', pincode='682001', city='Kochi'))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("South Greens doesn't deliver to Kerala", response.data['error'])
        self.assertFalse(Order.objects.exists())

    def test_other_state_in_region_still_allowed(self, *_mocks):
        SellerExcludedState.objects.create(seller=self.profile, state_code='KL')

        response = self._checkout_to(SOUTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_unrecognised_state_blocked_only_when_seller_has_exclusions(self, *_mocks):
        misspelt = dict(state='Karnatka', pincode='560001', city='Bengaluru')
        self.assertEqual(self._checkout_to(misspelt).status_code, status.HTTP_201_CREATED)

        Order.objects.all().delete()
        SellerExcludedState.objects.create(seller=self.profile, state_code='KL')

        response = self._checkout_to(misspelt)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('valid state', response.data['error'])

    def test_one_time_address_in_excluded_state_is_blocked(self, *_mocks):
        SellerExcludedState.objects.create(seller=self.profile, state_code='TN')

        response = self._guest_checkout_to(dict(state='Tamil Nadu', pincode='600001', city='Chennai'))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("doesn't deliver to Tamil Nadu", response.data['error'])


    def test_pincode_from_another_state_is_rejected(self, *_mocks):
        # Seller serves the south; the PIN is in Andhra Pradesh but the state says Himachal
        response = self._checkout_to(dict(state='Himachal Pradesh', pincode='517128', city='Yadamari'))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("PIN code 517128 doesn't belong to Himachal Pradesh", response.data['error'])
        self.assertFalse(Order.objects.exists())

    def test_one_time_address_with_mismatched_pincode_is_rejected(self, *_mocks):
        response = self._guest_checkout_to(dict(state='Kerala', pincode='110001', city='Kochi'))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("doesn't belong to Kerala", response.data['error'])

    def test_matching_pincode_and_state_is_accepted(self, *_mocks):
        response = self._checkout_to(dict(state='Andhra Pradesh', pincode='517128', city='Yadamari'))

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_saved_address_uses_its_own_pincode_over_request_pincode(self, *_mocks):
        # UI sent the saved address id with a PIN typed for a different address;
        # the order ships to the saved address, so that is what gets checked.
        address = ShippingAddress.objects.create(
            user=self.buyer, full_name='Buyer', phone='9876543210', email='region-buyer@test.com',
            address_line1='1-16', state='Andhra Pradesh', pincode='517128', city='Yadamari',
        )
        response = self.client.post('/api/orders/checkout/', {
            'cart_id': str(self.cart.id), 'address_id': str(address.id), 'pincode': '174033',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(Order.objects.get().shipping_address['pincode'], '517128')


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
@patch('orders.views.check_pincode_deliverable', return_value=(True, 'Delivery available.'))
@patch('orders.views.create_razorpay_order', return_value=FAKE_RAZORPAY_ORDER)
@patch('payments.tasks.schedule_payment_checks')
class MultiSellerCheckoutRegionTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.buyer = User.objects.create_user(email='multi@test.com', username='multi', password='Pass@12345', role='collector')
        self.client.force_authenticate(user=self.buyer)
        self.cart = Cart.objects.create(user=self.buyer)
        self._seller('south-store', 'South Store', ships_to_north=False, south_price=30)
        self._seller('all-store', 'All Store', south_price=20)
        PaymentGatewaySettings.objects.update_or_create(pk=1, defaults={'active_gateway': 'razorpay'})

    def _seller(self, slug, store_name, south_price, **profile_fields):
        seller = User.objects.create_user(email=f'{slug}@test.com', username=slug, password='Pass@12345', role='grower')
        profile = SellerProfile.objects.create(user=seller, store_name=store_name, slug=slug, **profile_fields)
        SellerShippingRate.objects.create(seller=profile, area='south', item_class='light', fee=south_price)
        product = Product.objects.create(name=f'{store_name} plant', seller=seller, is_active=True, is_draft=False)
        variant = ProductVariant.objects.create(
            product=product, name='Standard', base_price=Decimal('100'), price=Decimal('110'), stock=10,
        )
        CartItem.objects.create(cart=self.cart, product=product, variant=variant, quantity=1)

    def _checkout(self, address_fields):
        address = ShippingAddress.objects.create(
            user=self.buyer, full_name='Buyer', phone='9876543210', email='multi@test.com',
            address_line1='1 Fern Road', **address_fields,
        )
        return self.client.post('/api/orders/checkout/', {
            'cart_id': str(self.cart.id), 'address_id': str(address.id),
        }, format='json')

    def test_names_the_seller_who_cannot_deliver(self, *_mocks):
        response = self._checkout(NORTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('South Store', response.data['error'])
        self.assertFalse(Order.objects.exists())

    def test_each_seller_charges_its_own_regional_fee(self, *_mocks):
        response = self._checkout(SOUTH_ADDRESS)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        fees = {
            sub.seller.seller_profile.slug: sub.shipping_fee
            for sub in SubOrder.objects.select_related('seller__seller_profile')
        }
        self.assertEqual(fees, {'south-store': Decimal('30'), 'all-store': Decimal('20')})
        self.assertEqual(Order.objects.get().shipping_fee, Decimal('50'))
