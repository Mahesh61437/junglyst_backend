"""
Self pick-up: buyers in the configured area (Bangalore by default) may collect a
seller's items instead of having them delivered.

A super admin controls it: a platform switch with the eligible PIN code prefixes,
plus a pick-up point per seller. Both are off until explicitly enabled.
"""
from core.config_utils import get_config, set_config

from .models import SellerPickupPoint

CONFIG_NAME = 'self_pickup'
DEFAULT_PINCODE_PREFIXES = ('560',)  # Bengaluru city
# The first three digits of an Indian PIN code identify the city or district.
SAME_AREA_DIGITS = 3


def get_pickup_settings() -> dict:
    data = get_config(CONFIG_NAME)
    if not isinstance(data, dict):
        data = {}
    prefixes = data.get('pincode_prefixes')
    if not isinstance(prefixes, list):
        prefixes = DEFAULT_PINCODE_PREFIXES
    return {
        'enabled': data.get('enabled') is True,
        'pincode_prefixes': [str(prefix) for prefix in prefixes if str(prefix).isdigit()],
    }


def save_pickup_settings(enabled: bool, pincode_prefixes: list) -> dict:
    set_config(CONFIG_NAME, {'enabled': enabled, 'pincode_prefixes': pincode_prefixes})
    return get_pickup_settings()


def is_pickup_pincode(pincode, pickup_settings=None) -> bool:
    pickup_settings = pickup_settings or get_pickup_settings()
    pincode = str(pincode or '').strip()
    if not pickup_settings['enabled'] or len(pincode) != 6 or not pincode.isdigit():
        return False
    return pincode.startswith(tuple(pickup_settings['pincode_prefixes']))


def pickup_points_for(seller_user_ids, pincode) -> dict:
    """{seller_user_id: SellerPickupPoint} a buyer at `pincode` may collect from.

    Only sellers whose pick-up point is in the buyer's own area qualify.
    """
    if not is_pickup_pincode(pincode):
        return {}
    points = SellerPickupPoint.objects.filter(
        is_enabled=True, seller__user_id__in=seller_user_ids,
        pincode__startswith=str(pincode).strip()[:SAME_AREA_DIGITS],
    ).select_related('seller')
    return {str(point.seller.user_id): point for point in points}
