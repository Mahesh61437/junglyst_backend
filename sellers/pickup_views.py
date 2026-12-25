import re
import uuid
from urllib.parse import urlsplit

from rest_framework import generics, permissions, serializers
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import IsAdminUser as IsSuperAdmin

from orders.models import FulfilmentMethod, SubOrder, SubOrderStatus

from .models import SellerPickupPoint, SellerProfile
from .pickup import get_pickup_settings, pickup_points_for, save_pickup_settings

MAX_SELLERS_PER_LOOKUP = 10
MAX_PINCODE_PREFIXES = 100
CLOSED_STATUSES = (SubOrderStatus.DELIVERED, SubOrderStatus.CANCELLED)
MAP_SHORT_HOSTS = ('maps.app.goo.gl', 'maps.google.com', 'maps.google.co.in')
MAP_PATH_HOSTS = ('goo.gl', 'google.com', 'www.google.com', 'google.co.in', 'www.google.co.in')
REQUIRED_WHEN_ENABLED = {
    'address': 'A pick-up address is required.',
    'pincode': 'The pick-up PIN code is required.',
    'contact_name': 'A contact name is required.',
    'contact_phone': 'A contact number is required.',
}


class PickupSettingsSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()
    pincode_prefixes = serializers.ListField(
        child=serializers.RegexField(r'^[1-9]\d{1,5}$', error_messages={
            'invalid': 'Each PIN code or prefix must be 2 to 6 digits and not start with 0.',
        }),
        max_length=MAX_PINCODE_PREFIXES,
    )

    def validate(self, attrs):
        if attrs['enabled'] and not attrs['pincode_prefixes']:
            raise serializers.ValidationError(
                {'pincode_prefixes': 'Add at least one PIN code prefix to enable self pick-up.'}
            )
        return attrs


class SellerPickupPointSerializer(serializers.ModelSerializer):
    contact_phone = serializers.RegexField(
        r'^\+?\d[\d -]{8,14}$', required=False, allow_blank=True, max_length=20,
        error_messages={'invalid': 'Enter a valid contact number.'},
    )

    def validate_map_link(self, value):
        if not value:
            return value
        link = urlsplit(value)
        is_maps = link.hostname in MAP_SHORT_HOSTS or (
            link.hostname in MAP_PATH_HOSTS and link.path.startswith('/maps')
        )
        if link.scheme != 'https' or not is_maps:
            raise serializers.ValidationError('Enter an https Google Maps link.')
        return value

    pincode = serializers.RegexField(
        r'^[1-9]\d{5}$', required=False, allow_blank=True,
        error_messages={'invalid': 'Enter a 6 digit PIN code.'},
    )

    class Meta:
        model = SellerPickupPoint
        fields = ('is_enabled', 'address', 'pincode', 'instructions', 'contact_name', 'contact_phone', 'map_link')

    def validate(self, attrs):
        is_enabled = attrs.get('is_enabled', getattr(self.instance, 'is_enabled', False))
        if is_enabled:
            errors = {
                field: message for field, message in REQUIRED_WHEN_ENABLED.items()
                if not attrs.get(field, getattr(self.instance, field, '')).strip()
            }
            if errors:
                raise serializers.ValidationError(errors)
        return attrs


class PickupSettingsView(APIView):
    """GET/PUT the platform-wide self pick-up switch and eligible PIN codes."""
    permission_classes = (IsSuperAdmin,)

    def get(self, request):
        return Response(get_pickup_settings())

    def put(self, request):
        serializer = PickupSettingsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(save_pickup_settings(**serializer.validated_data))


def _suggested_pincode(profile) -> str:
    """The PIN code written in the seller's address, else the one on their profile."""
    address_pincodes = re.findall(r'\b[1-9]\d{5}\b', profile.pickup_address or '')
    return address_pincodes[-1] if address_pincodes else (profile.location_pincode or '')


def _pickup_row(profile) -> dict:
    point = getattr(profile, 'self_pickup', None)
    profile_address = ', '.join(part for part in (
        profile.pickup_address, profile.location_city, profile.location_pincode,
    ) if part)
    return {
        'seller_profile_id': profile.id,
        'store_name': profile.store_name,
        'is_enabled': bool(point and point.is_enabled),
        'address': point.address if point else '',
        'pincode': point.pincode if point else '',
        'suggested_pincode': _suggested_pincode(profile),
        'instructions': point.instructions if point else '',
        'contact_name': point.contact_name if point else '',
        'contact_phone': point.contact_phone if point else '',
        'map_link': point.map_link if point else '',
        'suggested_contact_name': profile.user.get_full_name() or profile.store_name,
        'suggested_contact_phone': profile.user.phone or '',
        'suggested_address': profile_address,
    }


class SellerPickupListPagination(PageNumberPagination):
    page_size = 50


class AdminSellerPickupListView(generics.ListAPIView):
    permission_classes = (IsSuperAdmin,)
    pagination_class = SellerPickupListPagination
    queryset = (
        SellerProfile.objects.filter(is_active=True)
        .select_related('self_pickup', 'user')
        .order_by('store_name')
    )

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.get_queryset())
        return self.get_paginated_response([_pickup_row(profile) for profile in page])


def _refresh_open_pickup_orders(seller_user_id, point) -> None:
    """Buyers still waiting to collect must see the current pick-up details."""
    details = {
        'pickup_instructions': point.instructions,
        'pickup_contact_name': point.contact_name,
        'pickup_contact_phone': point.contact_phone,
        'pickup_map_link': point.map_link,
    }
    if point.address:  # never blank the address a buyer was given
        details['pickup_address'] = point.address
    SubOrder.objects.filter(
        seller_id=seller_user_id, fulfilment_method=FulfilmentMethod.PICKUP,
    ).exclude(status__in=CLOSED_STATUSES).update(**details)


class AdminSellerPickupDetailView(APIView):
    permission_classes = (IsSuperAdmin,)

    def patch(self, request, pk):
        profile = generics.get_object_or_404(SellerProfile, pk=pk)
        point = SellerPickupPoint.objects.filter(seller=profile).first()
        serializer = SellerPickupPointSerializer(point, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        profile.self_pickup = point = serializer.save(seller=profile)
        _refresh_open_pickup_orders(profile.user_id, point)
        return Response(_pickup_row(profile))


class PickupOptionsView(APIView):
    """
    GET ?pincode=560001&seller_ids=<uuid>,<uuid>
    Which of these sellers a buyer at that PIN code may collect from.
    """
    permission_classes = (permissions.AllowAny,)

    def get(self, request):
        raw_ids = [value for value in request.query_params.get('seller_ids', '').split(',') if value]
        try:
            seller_ids = [uuid.UUID(value) for value in raw_ids[:MAX_SELLERS_PER_LOOKUP]]
        except ValueError:
            return Response({'error': 'seller_ids must be valid IDs'}, status=400)
        points = pickup_points_for(seller_ids, request.query_params.get('pincode'))
        return Response({'options': {
            seller_id: {
                'store_name': point.seller.store_name,
                'address': point.address,
                'instructions': point.instructions,
            }
            for seller_id, point in points.items()
        }})
