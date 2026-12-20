from rest_framework import serializers
from django.db import models
from .models import Order, OrderItem, SubOrder
from .order_types import summarize_booking
from shipping.serializers import ShipmentSerializer


class BookingSummaryMixin(serializers.Serializer):
    """Adds `booking` — what a non-product order booked (null for products)."""
    booking = serializers.SerializerMethodField()

    def get_booking(self, obj):
        return summarize_booking(obj)


# ── Item serializers ──────────────────────────────────────────────────────────

class OrderItemListSerializer(serializers.ModelSerializer):
    """Lean item serializer for the order list endpoint — no extra DB hits."""
    product_image = serializers.SerializerMethodField()

    class Meta:
        model = OrderItem
        fields = ('id', 'product_name', 'variant_name', 'unit_price', 'quantity', 'product_image')

    def get_product_image(self, obj):
        if not obj.product:
            return None
        # Reads from prefetch cache — no extra query when called from OrderListView
        images = obj.product.images.all()
        img = next((i for i in images if i.is_primary), None) or next(iter(images), None)
        return img.image_url if img else None


class OrderItemSerializer(serializers.ModelSerializer):
    """Full item serializer for the order detail endpoint."""
    product_image = serializers.SerializerMethodField()

    class Meta:
        model = OrderItem
        fields = (
            'id', 'product', 'variant', 'product_name', 'variant_name',
            'unit_price', 'gst_percentage', 'quantity', 'discount_amount', 'seller', 'product_image',
        )

    def get_product_image(self, obj):
        if not obj.product:
            return None
        images = obj.product.images.all()
        img = next((i for i in images if i.is_primary), None) or next(iter(images), None)
        return img.image_url if img else None


# ── Order list serializer ─────────────────────────────────────────────────────

class SubOrderListSerializer(serializers.ModelSerializer):
    """Lean sub-order serializer for the order list endpoint."""
    items = OrderItemListSerializer(many=True, read_only=True)
    seller_name = serializers.SerializerMethodField()
    shipment = serializers.SerializerMethodField()

    class Meta:
        model = SubOrder
        fields = (
            'id', 'sub_order_number', 'status', 'seller', 'seller_name',
            'subtotal', 'shipping_fee', 'discount_amount', 'seller_total',
            'awb_number', 'courier_name',
            'fulfilment_method', 'pickup_address', 'pickup_instructions', 'pickup_contact_name', 'pickup_contact_phone', 'pickup_map_link',
            'created_at', 'items', 'shipment',
        )

    def get_seller_name(self, obj):
        try:
            return obj.seller.seller_profile.store_name
        except Exception:
            return obj.seller.get_full_name() or obj.seller.username

    def get_shipment(self, obj):
        shipment = obj.order.shipments.filter(seller=obj.seller).first()
        if not shipment:
            return None
        from shipping.serializers import ShipmentSerializer
        return ShipmentSerializer(shipment).data


class OrderListSerializer(BookingSummaryMixin, serializers.ModelSerializer):
    """Minimal serializer for GET /orders/ — only what the profile history tab needs."""
    items = OrderItemListSerializer(many=True, read_only=True)
    sub_orders = SubOrderListSerializer(many=True, read_only=True)

    class Meta:
        model = Order
        fields = (
            'id', 'order_number', 'order_type', 'status', 'payment_status',
            'subtotal', 'shipping_fee', 'discount_amount', 'total_amount',
            'is_paid', 'created_at', 'shipping_address',
            'items', 'sub_orders', 'booking',
        )


# ── Order detail serializer ───────────────────────────────────────────────────

class SubOrderSerializer(serializers.ModelSerializer):
    items = OrderItemSerializer(many=True, read_only=True)
    seller_name = serializers.SerializerMethodField()
    shipment = serializers.SerializerMethodField()
    dispatch_hours_remaining = serializers.SerializerMethodField()

    class Meta:
        model = SubOrder
        fields = (
            'id', 'sub_order_number', 'status', 'seller', 'seller_name',
            'subtotal', 'shipping_fee', 'discount_amount', 'seller_total',
            'confirmed_at', 'dispatch_deadline', 'dispatch_hours_remaining',
            'packaging_photos',
            'actual_weight_grams', 'actual_length_cm', 'actual_breadth_cm', 'actual_height_cm',
            'awb_number', 'courier_name',
            'fulfilment_method', 'pickup_address', 'pickup_instructions', 'pickup_contact_name', 'pickup_contact_phone', 'pickup_map_link',
            'created_at', 'updated_at',
            'items', 'shipment',
        )

    def get_seller_name(self, obj):
        try:
            return obj.seller.seller_profile.store_name
        except Exception:
            return obj.seller.get_full_name() or obj.seller.username

    def get_shipment(self, obj):
        # Use the prefetched attr set by OrderDetailView — avoids one query per sub-order
        shipments = getattr(obj.order, 'shipments_prefetched', None)
        if shipments is not None:
            shipment = next((s for s in shipments if s.seller_id == obj.seller_id), None)
        else:
            shipment = obj.order.shipments.filter(seller=obj.seller).first()
        return ShipmentSerializer(shipment).data if shipment else None

    def get_dispatch_hours_remaining(self, obj):
        if not obj.dispatch_deadline:
            return None
        from django.utils import timezone
        delta = obj.dispatch_deadline - timezone.now()
        return max(0, round(delta.total_seconds() / 3600, 1))


class OrderDetailSerializer(BookingSummaryMixin, serializers.ModelSerializer):
    """Full serializer for GET /orders/<pk>/ — all nested data."""
    items = OrderItemSerializer(many=True, read_only=True)
    sub_orders = SubOrderSerializer(many=True, read_only=True)
    shipments = ShipmentSerializer(many=True, read_only=True)

    class Meta:
        model = Order
        fields = (
            'id', 'order_number', 'order_type', 'status', 'payment_status',
            'user', 'guest_email', 'guest_phone',
            'shipping_address',
            'subtotal', 'shipping_fee', 'gst_total',
            'coupon_code', 'discount_amount', 'total_amount',
            'awb_number', 'courier_name', 'estimated_delivery',
            'is_paid', 'created_at', 'updated_at',
            'items', 'sub_orders', 'shipments', 'booking',
        )


# Alias so checkout response (which serializes after create) keeps working
OrderSerializer = OrderDetailSerializer


# ── Seller serializers ────────────────────────────────────────────────────────

def _parse_shipping_address(raw):
    """shipping_address is stored as JSONField but may also arrive as a JSON string.
    Always return a dict so downstream getters don't have to handle both shapes."""
    if isinstance(raw, str):
        import json
        try:
            return json.loads(raw)
        except Exception:
            return {}
    return raw if isinstance(raw, dict) else {}


class SellerSubOrderSerializer(serializers.ModelSerializer):
    """Sub-order view for the seller dashboard — seller sees only their sub-order."""
    items = OrderItemSerializer(many=True, read_only=True)
    shipment = serializers.SerializerMethodField()
    dispatch_hours_remaining = serializers.SerializerMethodField()
    buyer_first_name = serializers.SerializerMethodField()
    buyer_full_name = serializers.SerializerMethodField()
    buyer_phone = serializers.SerializerMethodField()
    buyer_address = serializers.SerializerMethodField()
    buyer_pincode = serializers.SerializerMethodField()

    class Meta:
        model = SubOrder
        fields = (
            'id', 'sub_order_number', 'status',
            'subtotal', 'shipping_fee', 'discount_amount', 'seller_total',
            'confirmed_at', 'dispatch_deadline', 'dispatch_hours_remaining',
            'packaging_photos',
            'actual_weight_grams', 'actual_length_cm', 'actual_breadth_cm', 'actual_height_cm',
            'awb_number', 'courier_name', 'booking_failure_reason',
            'fulfilment_method', 'pickup_address', 'pickup_instructions', 'pickup_contact_name', 'pickup_contact_phone', 'pickup_map_link',
            'created_at', 'updated_at',
            'items', 'shipment',
            'buyer_first_name', 'buyer_full_name', 'buyer_phone',
            'buyer_address', 'buyer_pincode',
        )

    def get_shipment(self, obj):
        # Use prefetched shipments (to_attr='seller_shipments') when available
        # to avoid N+1 queries on the fulfillment page.
        prefetched = getattr(obj.order, 'seller_shipments', None)
        if prefetched is not None:
            shipment = prefetched[0] if prefetched else None
        else:
            shipment = obj.order.shipments.filter(seller=obj.seller).first()
        return ShipmentSerializer(shipment).data if shipment else None

    def get_dispatch_hours_remaining(self, obj):
        if not obj.dispatch_deadline:
            return None
        from django.utils import timezone
        delta = obj.dispatch_deadline - timezone.now()
        return max(0, round(delta.total_seconds() / 3600, 1))

    def get_buyer_first_name(self, obj):
        addr = _parse_shipping_address(obj.order.shipping_address)
        full = addr.get('full_name') or ''
        first_from_full = full.split()[0] if full else ''
        return (
            addr.get('firstName')
            or first_from_full
            or (obj.order.user.first_name if obj.order.user else '')
            or (obj.order.user.username if obj.order.user else '')
            or 'Buyer'
        )

    def get_buyer_full_name(self, obj):
        addr = _parse_shipping_address(obj.order.shipping_address)
        return (
            addr.get('full_name')
            or addr.get('name')
            or (obj.order.user.get_full_name() if obj.order.user else '')
            or self.get_buyer_first_name(obj)
        )

    def get_buyer_phone(self, obj):
        addr = _parse_shipping_address(obj.order.shipping_address)
        return (
            addr.get('phone')
            or addr.get('mobile')
            or addr.get('phone_number')
            or (getattr(obj.order.user, 'phone', None) if obj.order.user else None)
            or ''
        )

    def get_buyer_address(self, obj):
        addr = _parse_shipping_address(obj.order.shipping_address)
        return {
            'address_line1': addr.get('address_line1') or addr.get('address1') or addr.get('line1') or '',
            'address_line2': addr.get('address_line2') or addr.get('address2') or addr.get('line2') or '',
            'landmark': addr.get('landmark') or '',
            'city': addr.get('city') or '',
            'state': addr.get('state') or '',
            'pincode': addr.get('pincode') or addr.get('zip') or addr.get('postal_code') or '',
            'country': addr.get('country') or 'India',
        }

    def get_buyer_pincode(self, obj):
        addr = _parse_shipping_address(obj.order.shipping_address)
        return addr.get('zip') or addr.get('pincode') or addr.get('postal_code') or '—'


class SellerOrderSerializer(serializers.ModelSerializer):
    """Kept for backwards-compat; wraps sub_orders for the requesting seller."""
    sub_orders = serializers.SerializerMethodField()
    my_item_count = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = (
            'id', 'order_number', 'status', 'is_paid',
            'shipping_address', 'total_amount',
            'created_at', 'updated_at',
            'sub_orders', 'my_item_count',
        )

    def _seller(self):
        return self.context['request'].user

    def get_sub_orders(self, obj):
        qs = obj.sub_orders.filter(seller=self._seller())
        return SellerSubOrderSerializer(qs, many=True, context=self.context).data

    def get_my_item_count(self, obj):
        return obj.items.filter(seller=self._seller()).count()


class OrderSuccessSerializer(BookingSummaryMixin, serializers.ModelSerializer):
    """
    Lightweight serializer for success page — only includes essential data:
    order_number, total_quantity, and total_amount.
    Optimized to reduce API response time.
    """
    total_quantity = serializers.SerializerMethodField()
    items = OrderItemListSerializer(many=True, read_only=True)
    pickup_coverage = serializers.ReadOnlyField()
    pickup_points = serializers.ReadOnlyField()

    class Meta:
        model = Order
        fields = (
            'id', 'order_number', 'order_type', 'total_quantity', 'total_amount', 'is_paid',
            'shipping_address', 'subtotal', 'shipping_fee', 'coupon_code', 'discount_amount', 'items',
            'booking', 'pickup_coverage', 'pickup_points',
        )

    def get_total_quantity(self, obj):
        """Calculate total items ordered across all order items."""
        return obj.items.aggregate(models.Sum('quantity'))['quantity__sum'] or 0


class OrderTrackingSerializer(serializers.ModelSerializer):
    """
    Lightweight tracking serializer — optimized for fast fetching.
    Only includes: order_id, order_number, order_quantity, payment_status, items, sub_order_details, shipment_details.
    """
    total_quantity = serializers.SerializerMethodField()
    payment_status = serializers.SerializerMethodField()
    items = serializers.SerializerMethodField()
    sub_orders = serializers.SerializerMethodField()

    booking = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = ('id', 'order_number', 'order_type', 'total_quantity', 'status', 'payment_status',
                  'shipping_address', 'items', 'sub_orders', 'booking', 'created_at')

    def get_booking(self, obj):
        # Public endpoint: only what the order number alone should reveal.
        return summarize_booking(obj, public=True)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if data.get('booking') is not None:
            # A workshop order's "address" is the attendee's name, phone and
            # email; never hand that to whoever holds the order number.
            data['shipping_address'] = None
        return data

    def get_total_quantity(self, obj):
        """Calculate total items ordered from pre-fetched items."""
        return sum(item.quantity for item in obj.items.all())

    def get_payment_status(self, obj):
        """Return payment status."""
        try:
            payment = obj.payment  # OneToOneField reverse accessor
        except Exception:
            payment = None

        return {
            'is_paid': obj.is_paid,
            'payment_method': payment.method if payment else None,
            'amount_paid': float(payment.amount) if payment else None,
        }

    def get_items(self, obj):
        """Return lightweight order items list from pre-fetched data."""
        return [
            {
                'id': str(item.id),
                'product_name': item.product_name or (item.product.name if item.product else 'Unknown'),
                'variant_name': item.variant_name or (item.variant.name if item.variant else 'Default'),
                'quantity': item.quantity,
                'unit_price': float(item.unit_price),
                'product_image': self._get_product_image_cached(item),
            }
            for item in obj.items.all()
        ]

    def get_sub_orders(self, obj):
        """Return only tracking-relevant sub-order data from pre-fetched relationships."""
        result = []
        for so in obj.sub_orders.all():
            items_data = [
                {
                    'product_name': item.product_name or (item.product.name if item.product else 'Unknown'),
                    'variant_name': item.variant_name or (item.variant.name if item.variant else 'Default'),
                    'quantity': item.quantity,
                    'unit_price': float(item.unit_price),
                    'product_image': self._get_product_image_cached(item),
                }
                for item in so.items.all()
            ]
            
            result.append({
                'id': str(so.id),
                'sub_order_number': so.sub_order_number,
                'status': so.status,
                'seller_name': self._get_seller_name_cached(so),
                'items': items_data,
                'fulfilment_method': so.fulfilment_method,
                'pickup_address': so.pickup_address,
                'pickup_instructions': so.pickup_instructions,
                'pickup_contact_name': so.pickup_contact_name,
                'pickup_contact_phone': so.pickup_contact_phone,
                'pickup_map_link': so.pickup_map_link,
                'awb_number': so.awb_number,
                'courier_name': so.courier_name,
                'shipment': self._get_shipment_data_cached(so),
            })
        return result

    def _get_product_image_cached(self, item):
        """Extract product image URL from pre-loaded product data."""
        try:
            if item.product and hasattr(item.product, 'images'):
                images = list(item.product.images.all()) if hasattr(item.product.images, 'all') else []
                if images:
                    primary = next((img for img in images if img.is_primary), None) or images[0]
                    return primary.image_url if hasattr(primary, 'image_url') else None
        except Exception:
            pass
        return None

    def _get_seller_name_cached(self, sub_order):
        """Extract seller name from pre-loaded data."""
        try:
            seller = sub_order.seller
            if hasattr(seller, 'seller_profile') and seller.seller_profile:
                return seller.seller_profile.store_name
            return seller.get_full_name() or seller.username
        except Exception:
            return 'Unknown Seller'

    def _get_shipment_data_cached(self, sub_order):
        """Return only tracking-relevant shipment data."""
        # Try to find shipment from pre-loaded shipments
        try:
            # Access the order's prefetched shipments
            if hasattr(sub_order, 'order') and hasattr(sub_order.order, 'shipments'):
                shipments = list(sub_order.order.shipments.all())
                shipment = next(
                    (s for s in shipments if s.seller_id == sub_order.seller_id), 
                    None
                )
                if shipment:
                    return {
                        'id': str(shipment.id),
                        'status': shipment.status,
                        'tracking_url': shipment.tracking_url,
                        'estimated_delivery': shipment.estimated_delivery.isoformat() if shipment.estimated_delivery else None,
                    }
        except Exception:
            pass
        return None
