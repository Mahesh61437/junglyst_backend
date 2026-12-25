"""
Shipping price for one seller's part of an order. The cart mirrors these rules in
junglyst_ui/src/utils/shippingRates.js — change both together.

A table is {area: {item_class: rule}}; a rule is {'fee': n} or order-value tiers.
The buyer's state beats their region, which beats 'all'. An order with light and
heavy items pays the higher of the two prices, once. No rule means free.
"""
ALL_AREAS = 'all'


def rate_table(rates) -> dict:
    table = {}
    for rate in rates:
        table.setdefault(rate.area, {})[rate.item_class] = rate.as_rule()
    return table


def item_classes(item_category) -> set:
    """Price columns a variant falls under. A 'hybrid' item counts as both."""
    if item_category == 'hybrid':
        return {'light', 'heavy'}
    return {'heavy'} if item_category == 'heavy' else {'light'}


def rule_fee(rule, subtotal) -> int:
    if 'fee' in rule:
        return rule['fee']
    if subtotal < rule['tier1_max']:
        return rule['tier1_fee']
    if subtotal < rule['tier2_max']:
        return rule['tier2_fee']
    return 0


def rule_for(table, region, state_code, item_class):
    for area in (state_code, region, ALL_AREAS):
        rule = table.get(area, {}).get(item_class)
        if rule:
            return rule
    return None


def shipping_fee(table, region, state_code, classes, subtotal) -> int:
    rules = [rule_for(table, region, state_code, item_class) for item_class in classes]
    return max((rule_fee(rule, subtotal) for rule in rules if rule), default=0)


def needs_area(table, region, state_code) -> bool:
    """True when the price depends on a part of the address we couldn't work out."""
    priced_by_region = any(area.islower() and area != ALL_AREAS for area in table)
    priced_by_state = any(area.isupper() for area in table)
    return (priced_by_state and not state_code) or (priced_by_region and not region)
