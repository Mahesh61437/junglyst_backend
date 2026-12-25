"""
Copy today's prices into SellerShippingRate so buyers keep paying the same:
region fees stay fixed prices, slabs become order-value prices. The one change:
mixed light+heavy orders now pay the higher of the two, so 'hybrid' slabs are
not carried over. Old columns and tables are left untouched.
"""
from django.db import migrations

ITEM_CLASSES = ('light', 'heavy')
REGION_FEE_COLUMNS = {
    'south': 'delivery_fee_south', 'north': 'delivery_fee_north', 'north_east': 'delivery_fee_north_east',
}


def _slab_price(config):
    if config is None:
        return {'fee': 0}
    return {
        **{field: max(int(getattr(config, field)), 0)
           for field in ('tier1_max', 'tier1_fee', 'tier2_max', 'tier2_fee')},
        'show_nudge_products': config.show_nudge_products,
    }


def copy_old_prices(apps, schema_editor):
    SellerProfile = apps.get_model('sellers', 'SellerProfile')
    Config = apps.get_model('sellers', 'SellerShippingConfig')
    Rate = apps.get_model('sellers', 'SellerShippingRate')

    configs = {(config.seller_id, config.item_category): config for config in Config.objects.all()}
    rows = []
    for profile in SellerProfile.objects.filter(shipping_rates__isnull=True):
        region_fees = {
            region: getattr(profile, column) for region, column in REGION_FEE_COLUMNS.items()
            if getattr(profile, column) is not None
        }
        slabs = {item_class: configs.get((profile.user_id, item_class)) for item_class in ITEM_CLASSES}
        if not region_fees and not any(slabs.values()):
            continue  # nothing priced: delivery stays free
        for item_class in ITEM_CLASSES:
            rows.append(Rate(seller=profile, area='all', item_class=item_class, **_slab_price(slabs[item_class])))
            rows.extend(
                Rate(seller=profile, area=region, item_class=item_class, fee=int(fee))
                for region, fee in region_fees.items()
            )
    Rate.objects.bulk_create(rows)


class Migration(migrations.Migration):
    dependencies = [('sellers', '0024_seller_shipping_rate')]
    operations = [migrations.RunPython(copy_old_prices, migrations.RunPython.noop)]
