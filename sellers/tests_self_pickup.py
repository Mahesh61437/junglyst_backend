from decimal import Decimal
from unittest.mock import patch

from django.core import mail
from django.test import override_settings
from rest_framework.test import APITestCase

from core.models import Category, Product, ProductVariant, User
from orders.email_utils import (
    send_admin_email, send_customer_email, send_ready_for_pickup_email, send_seller_emails,
)
from orders.serializers import OrderSuccessSerializer
from orders.models import Order, SubOrder
from orders.tasks import new_order_notification
from sellers.models import SellerPickupPoint, SellerProfile, SellerShippingRate
from sellers.pickup import is_pickup_pincode, save_pickup_settings
from shipping.models import ShippingAddress
from shipping.tasks import create_shipment_task

SETTINGS_URL = '/api/sellers/self-pickup/settings/'
SELLERS_URL = '/api/sellers/self-pickup/sellers/'
OPTIONS_URL = '/api/sellers/self-pickup/options/'


def make_seller(number):
    user = User.objects.create_user(
        username=f'seller{number}', email=f'seller{number}@example.com',
        password='test-pass-123', role='grower', is_staff=True,  # as approved sellers are
    )
    profile = SellerProfile.objects.create(
        user=user, store_name=f'Store {number}', slug=f'store-{number}',
        shipping_days=[0, 1, 2, 3, 4, 5, 6],
    )
    set_price(profile, 80, area='south')
    return user, profile


def set_price(profile, fee, area):
    SellerShippingRate.objects.create(seller=profile, area=area, item_class='light', fee=fee)


class SelfPickupTestCase(APITestCase):
    def setUp(self):
        self.seller, self.profile = make_seller(1)
        self.admin = User.objects.create_user(
            username='boss', email='boss@example.com', password='test-pass-123',
            is_staff=True, is_superuser=True,
        )
        self.buyer = User.objects.create_user(
            username='buyer', email='buyer@example.com', password='test-pass-123',
        )

    def enable_pickup(self):
        save_pickup_settings(True, ['560'])
        SellerPickupPoint.objects.create(
            seller=self.profile, is_enabled=True, address='12 Fern Road, Bengaluru', pincode='560038',
            instructions='Sat 10-4',
            contact_name='Ravi', contact_phone='9876543210',
        )


class EligibilityTests(SelfPickupTestCase):
    def test_disabled_until_an_admin_turns_it_on(self):
        self.assertFalse(is_pickup_pincode('560001'))

    def test_only_configured_prefixes_match(self):
        save_pickup_settings(True, ['560', '562106'])
        self.assertTrue(is_pickup_pincode('560001'))
        self.assertTrue(is_pickup_pincode('562106'))
        for pincode in ('562100', '600001', '56000', 'abcdef', '', None):
            self.assertFalse(is_pickup_pincode(pincode), pincode)

    def test_options_list_only_enabled_sellers_for_eligible_pincodes(self):
        self.enable_pickup()
        other_user, other_profile = make_seller(2)
        SellerPickupPoint.objects.create(seller=other_profile, is_enabled=False, address='x')
        ids = f'{self.seller.id},{other_user.id}'

        options = self.client.get(OPTIONS_URL, {'pincode': '560001', 'seller_ids': ids}).data['options']
        self.assertEqual(list(options), [str(self.seller.id)])
        self.assertEqual(options[str(self.seller.id)]['address'], '12 Fern Road, Bengaluru')

        outside = self.client.get(OPTIONS_URL, {'pincode': '600001', 'seller_ids': ids})
        self.assertEqual(outside.data['options'], {})

    def test_options_reject_bad_seller_ids(self):
        response = self.client.get(OPTIONS_URL, {'pincode': '560001', 'seller_ids': 'nope'})
        self.assertEqual(response.status_code, 400)


class AdminSettingsTests(SelfPickupTestCase):
    def test_only_super_admins_can_read_or_change_settings(self):
        detail = f'{SELLERS_URL}{self.profile.id}/'
        for user in (None, self.buyer, self.seller):
            self.client.force_authenticate(user)
            responses = (
                self.client.get(SETTINGS_URL),
                self.client.put(SETTINGS_URL, {'enabled': True, 'pincode_prefixes': ['560']}, format='json'),
                self.client.get(SELLERS_URL),
                self.client.patch(detail, {'is_enabled': True, 'address': 'x'}, format='json'),
            )
            for response in responses:
                self.assertIn(response.status_code, (401, 403))
        self.assertFalse(SellerPickupPoint.objects.exists())

    def test_admin_saves_and_validates_area(self):
        self.client.force_authenticate(self.admin)
        saved = self.client.put(SETTINGS_URL, {'enabled': True, 'pincode_prefixes': ['560', '562']}, format='json')
        self.assertEqual(saved.data, {'enabled': True, 'pincode_prefixes': ['560', '562']})
        for body in (
            {'enabled': True, 'pincode_prefixes': []},
            {'enabled': True, 'pincode_prefixes': ['bang']},
            {'enabled': True},
        ):
            self.assertEqual(self.client.put(SETTINGS_URL, body, format='json').status_code, 400, body)

    def test_admin_enables_a_seller_only_with_an_address(self):
        self.client.force_authenticate(self.admin)
        url = f'{SELLERS_URL}{self.profile.id}/'
        self.assertEqual(self.client.patch(url, {'is_enabled': True}, format='json').status_code, 400)
        response = self.client.patch(url, {
            'is_enabled': True, 'address': '1 Lane', 'pincode': '560001', 'contact_name': 'Ravi', 'contact_phone': '9876543210',
        }, format='json')
        self.assertTrue(response.data['is_enabled'])
        listed = self.client.get(SELLERS_URL).data['results']
        self.assertEqual(listed[0]['address'], '1 Lane')

    def test_seller_list_uses_a_fixed_number_of_queries(self):
        for number in range(2, 6):
            make_seller(number)
        self.client.force_authenticate(self.admin)
        with self.assertNumQueries(2):  # count + page
            self.client.get(SELLERS_URL)


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
@patch('orders.views.create_cashfree_order', return_value={'order_id': 'cf_test', 'payment_session_id': 's'})
@patch('orders.views.create_razorpay_order', return_value={'id': 'order_test'})
@patch('payments.tasks.schedule_payment_checks')
@patch('orders.views.check_pincode_deliverable', return_value=(True, ''))
class PickupOrderTests(SelfPickupTestCase):
    def setUp(self):
        super().setUp()
        self.enable_pickup()
        category = Category.objects.create(name='Plants', shipping_type='plant')
        product = Product.objects.create(name='Fern', slug='fern', seller=self.seller, description='d')
        product.categories.add(category)
        self.variant = ProductVariant.objects.create(product=product, name='Pot', base_price=100, stock=5, sku='F1')
        self.variant.refresh_from_db()
        self.client.force_authenticate(self.buyer)

    def checkout(self, pincode='560001', state='Karnataka', **extra):
        address = ShippingAddress.objects.create(
            user=self.buyer, full_name='Buyer', phone='9999999999', address_line1='1 Road',
            city='City', state=state, pincode=pincode,
        )
        return self.client.post('/api/orders/checkout/', {
            'items': [{'variant_id': str(self.variant.id), 'quantity': 1}],
            'address_id': str(address.id), **extra,
        }, format='json')

    def place_pickup_order(self):
        response = self.checkout(pickup_seller_ids=[str(self.seller.id)])
        self.assertEqual(response.status_code, 201, response.data)
        sub_order = SubOrder.objects.get()
        sub_order.status = 'placed'
        sub_order.save()
        self.client.force_authenticate(self.seller)
        return sub_order

    def test_pickup_charges_no_shipping_and_snapshots_the_point(self, *_mocks):
        self.assertEqual(self.checkout(pickup_seller_ids=[str(self.seller.id)]).status_code, 201)
        order, sub_order = Order.objects.get(), SubOrder.objects.get()
        self.assertEqual(order.shipping_fee, 0)
        self.assertEqual(order.total_amount, self.variant.price)
        self.assertTrue(sub_order.is_pickup)
        self.assertEqual(sub_order.pickup_address, '12 Fern Road, Bengaluru')
        self.assertEqual(sub_order.promised_delivery_min, sub_order.promised_ship_date)

    def test_pickup_is_free_even_with_a_state_fee(self, *_mocks):
        set_price(self.seller.seller_profile, 250, area='KA')

        self.assertEqual(self.checkout(pickup_seller_ids=[str(self.seller.id)]).status_code, 201)
        self.assertEqual(Order.objects.get().shipping_fee, 0)

    def test_delivery_stays_the_default_and_is_charged(self, *_mocks):
        self.assertEqual(self.checkout().status_code, 201)
        self.assertEqual(Order.objects.get().shipping_fee, Decimal('80'))
        self.assertFalse(SubOrder.objects.get().is_pickup)

    def test_pickup_rejected_outside_the_area(self, *_mocks):
        response = self.checkout('600001', 'Tamil Nadu', pickup_seller_ids=[str(self.seller.id)])
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Order.objects.exists())

    def test_pickup_rejected_when_seller_is_disabled(self, *_mocks):
        SellerPickupPoint.objects.update(is_enabled=False)
        response = self.checkout(pickup_seller_ids=[str(self.seller.id)])
        self.assertEqual(response.status_code, 400)

    def test_pickup_flow_skips_courier_and_ends_collected(self, *_mocks):
        sub_order = self.place_pickup_order()
        base = f'/api/orders/seller/sub-orders/{sub_order.id}'

        with patch('shipping.tasks.create_shipment_task.delay') as book:
            self.assertEqual(self.client.post(f'{base}/confirm/').data['status'], 'confirmed')
        book.assert_not_called()
        for response in (
            self.client.post(f'{base}/ship/', {'awb_number': 'A1'}),
            self.client.post(f'{base}/upload-photo/', {'photo_url': 'u'}),
            self.client.patch(f'{base}/shipment-details/', {'actual_weight_grams': 5}),
            self.client.post('/api/orders/ship-now/', {'order_id': str(sub_order.order_id)}),
            self.client.patch(f'{base}/status/', {'status': 'shipped'}),
        ):
            self.assertEqual(response.status_code, 400, response.data)

        ready = self.client.patch(f'{base}/status/', {'status': 'ready_for_pickup'})
        self.assertEqual(ready.status_code, 200)
        self.assertIn('12 Fern Road', mail.outbox[-1].body)
        collected = self.client.patch(f'{base}/status/', {'status': 'delivered'})
        self.assertEqual(collected.data['status'], 'delivered')
        self.assertEqual(sub_order.settlement.amount, self.variant.price)

    def test_shipment_task_refuses_pickup_orders(self, *_mocks):
        sub_order = self.place_pickup_order()
        result = create_shipment_task(str(sub_order.order_id), str(self.seller.id), None, str(sub_order.id))
        self.assertIn('self pick-up', result)

    def test_admin_cannot_force_pickup_status_on_a_delivery(self, *_mocks):
        self.checkout()
        self.client.force_authenticate(self.admin)
        response = self.client.patch(
            f'/api/orders/admin/sub-orders/{SubOrder.objects.get().id}/status/',
            {'status': 'ready_for_pickup'},
        )
        self.assertEqual(response.status_code, 400)

    def test_seller_and_admins_are_told_it_is_self_pickup(self, *_mocks):
        sub_order = self.place_pickup_order()
        notification = new_order_notification(sub_order, 1)
        self.assertEqual(notification.title, 'New Self Pick-up Order!')
        self.assertIn('do not ship', notification.message)

        send_seller_emails(sub_order.order)
        self.assertTrue(mail.outbox[-1].subject.startswith('[SELF PICK-UP]'))
        send_admin_email(sub_order.order, ['boss@example.com'])
        self.assertTrue(mail.outbox[-1].subject.startswith('[SELF PICK-UP]'))
        self.assertIn('<strong>SELF PICK-UP</strong>', mail.outbox[-1].body)

        self.client.force_authenticate(self.admin)
        rows = self.client.get('/api/analytics/super-admin/dashboard/').data['orders']
        row = (rows['all'] + rows['unpaid'])[0]
        self.assertEqual(row['fulfilment_method'], 'pickup')
        address = sub_order.order.shipping_address
        self.assertEqual(row['buyer_name'], address['full_name'])
        self.assertEqual(row['buyer_phone'], address['phone'])

    def test_delivery_orders_are_not_labelled_as_pickup(self, *_mocks):
        self.checkout()
        sub_order = SubOrder.objects.get()
        self.assertEqual(new_order_notification(sub_order, 2).title, 'New Order Received!')
        send_admin_email(sub_order.order, ['boss@example.com'])
        self.assertNotIn('SELF PICK-UP', mail.outbox[-1].subject + mail.outbox[-1].body)

    def test_confirmation_says_self_pickup_instead_of_shipping(self, *_mocks):
        sub_order = self.place_pickup_order()
        order = sub_order.order
        self.assertEqual(order.pickup_coverage, 'all')
        self.assertEqual(OrderSuccessSerializer(order).data['pickup_coverage'], 'all')

        send_customer_email(order)
        body = mail.outbox[-1].body
        self.assertIn('Shipping: Self pick-up', body)
        self.assertIn('Expected delivery: Self pick-up', body)
        self.assertNotIn('will be dispatched soon', body)

    def test_delivery_confirmation_is_unchanged(self, *_mocks):
        self.checkout()
        order = Order.objects.get()
        self.assertEqual(order.pickup_coverage, 'none')
        send_customer_email(order)
        self.assertIn('will be dispatched soon', mail.outbox[-1].body)
        self.assertNotIn('Self pick-up', mail.outbox[-1].body)

    def test_buyer_gets_the_pickup_contact(self, *_mocks):
        sub_order = self.place_pickup_order()
        order = sub_order.order
        self.assertEqual(sub_order.pickup_contact_phone, '9876543210')
        data = OrderSuccessSerializer(order).data
        self.assertEqual(data['pickup_points'][0]['pickup_contact_name'], 'Ravi')
        send_customer_email(order)
        self.assertIn('Ravi - 9876543210', mail.outbox[-1].body)

    def test_new_contact_reaches_open_orders_only(self, *_mocks):
        sub_order = self.place_pickup_order()
        url = f'{SELLERS_URL}{self.profile.id}/'
        self.client.force_authenticate(self.admin)

        self.assertEqual(self.client.patch(url, {'contact_phone': '9000000000'}).status_code, 200)
        sub_order.refresh_from_db()
        self.assertEqual(sub_order.pickup_contact_phone, '9000000000')

        sub_order.status = 'delivered'
        sub_order.save(update_fields=['status'])
        self.client.patch(url, {'contact_phone': '9111111111'})
        sub_order.refresh_from_db()
        self.assertEqual(sub_order.pickup_contact_phone, '9000000000')

    def test_enabled_seller_needs_a_valid_contact(self, *_mocks):
        url = f'{SELLERS_URL}{self.profile.id}/'
        self.client.force_authenticate(self.admin)
        for payload in ({'contact_phone': ''}, {'contact_name': ' '}, {'contact_phone': 'call me'}):
            self.assertEqual(self.client.patch(url, payload).status_code, 400, payload)

    def test_public_tracking_shows_the_contact_and_map(self, *_mocks):
        sub_order = self.place_pickup_order()
        self.client.force_authenticate(self.admin)
        link = 'https://maps.app.goo.gl/abc123'
        self.client.patch(f'{SELLERS_URL}{self.profile.id}/', {'map_link': link})
        self.client.force_authenticate(None)

        response = self.client.get('/api/orders/track/', {'order_number': sub_order.order.order_number})
        tracked = response.data['sub_orders'][0]
        self.assertEqual(tracked['pickup_contact_phone'], '9876543210')
        self.assertEqual(tracked['pickup_map_link'], link)
        send_ready_for_pickup_email(sub_order.__class__.objects.get(pk=sub_order.pk))
        self.assertIn(f'href="{link}"', mail.outbox[-1].body)

    def test_map_link_is_optional_and_must_be_google_maps(self, *_mocks):
        url = f'{SELLERS_URL}{self.profile.id}/'
        self.client.force_authenticate(self.admin)
        for link in ('', 'https://www.google.com/maps/place/x', 'https://maps.google.com/?q=1,2'):
            self.assertEqual(self.client.patch(url, {'map_link': link}).status_code, 200, link)
        for link in ('http://maps.app.goo.gl/a', 'https://evil.example/maps',
                     'https://google.com.evil.example/maps', 'https://www.google.com/url?q=x',
                     'javascript:alert(1)'):
            self.assertEqual(self.client.patch(url, {'map_link': link}).status_code, 400, link)

    def test_new_timings_and_address_reach_open_orders(self, *_mocks):
        sub_order = self.place_pickup_order()
        url = f'{SELLERS_URL}{self.profile.id}/'
        self.client.force_authenticate(self.admin)

        self.client.patch(url, {'instructions': '10AM to 5PM', 'address': '9 New Road'})
        sub_order.refresh_from_db()
        self.assertEqual(sub_order.pickup_instructions, '10AM to 5PM')
        self.assertEqual(sub_order.pickup_address, '9 New Road')

        self.client.patch(url, {'is_enabled': False, 'address': ''})
        sub_order.refresh_from_db()
        self.assertEqual(sub_order.pickup_address, '9 New Road')

    def test_only_sellers_in_the_buyers_area_offer_pickup(self, *_mocks):
        other_user, other_profile = make_seller(2)
        SellerPickupPoint.objects.create(
            seller=other_profile, is_enabled=True, address='Anna Salai, Chennai', pincode='600002',
        )
        save_pickup_settings(True, ['560', '600'])
        ids = f'{self.seller.id},{other_user.id}'

        for pincode, expected in (('560001', self.seller), ('600001', other_user), ('570001', None)):
            options = self.client.get(OPTIONS_URL, {'pincode': pincode, 'seller_ids': ids}).data['options']
            self.assertEqual(list(options), [str(expected.id)] if expected else [], pincode)

    def test_mixed_cart_collects_locally_and_delivers_the_rest(self, *_mocks):
        other_user, other_profile = make_seller(2)
        SellerPickupPoint.objects.create(
            seller=other_profile, is_enabled=True, address='Anna Salai, Chennai', pincode='600002',
        )
        category = Category.objects.get(name='Plants')
        product = Product.objects.create(name='Moss', slug='moss', seller=other_user, description='d')
        product.categories.add(category)
        variant = ProductVariant.objects.create(product=product, name='Cup', base_price=200, stock=5)
        both = [{'variant_id': str(item.id), 'quantity': 1} for item in (self.variant, variant)]

        rejected = self.checkout(items=both, pickup_seller_ids=[str(other_user.id)])
        self.assertEqual(rejected.status_code, 400)

        response = self.checkout(items=both, pickup_seller_ids=[str(self.seller.id)])
        self.assertEqual(response.status_code, 201, response.data)
        methods = {sub.seller_id: sub.fulfilment_method for sub in SubOrder.objects.all()}
        self.assertEqual(methods, {self.seller.id: 'pickup', other_user.id: 'delivery'})
        self.assertEqual(Order.objects.get().pickup_coverage, 'some')
